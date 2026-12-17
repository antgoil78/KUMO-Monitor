"""Shared visual layout, independent of dependency rules and engine revisions."""
import json
import math

import config
import snowflake_client as sf

COLORS = {'#53d397', '#e1b45d', '#7ba7e1', '#ff787c'}
CONFLICT_MESSAGE = 'The shared layout changed since loading. Discard your draft and refresh before saving again.'


class LayoutConflict(ValueError):
    pass


def empty():
    return dict(ok=True, revision=0, layout=dict(positions={}, notes=[]))


def number(value, minimum=-10000000, maximum=10000000):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError('Layout coordinates and sizes must be finite numbers within bounds')
    return value


def position(value):
    if not isinstance(value, dict) or set(value) != {'x', 'y'}:
        raise ValueError('A layout position requires x and y')
    return dict(x=number(value['x']), y=number(value['y']))


def identifier(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError('Layout object IDs must contain 1–256 characters')
    return value


def validate(body):
    if not isinstance(body, dict) or set(body) != {'revision', 'layout'}:
        raise ValueError('Supply revision and layout')
    revision = body['revision']
    if isinstance(revision, bool) or not isinstance(revision, int) or not 0 <= revision < 2**53:
        raise ValueError('A nonnegative layout revision is required')
    layout = body['layout']
    if not isinstance(layout, dict) or set(layout) not in ({'positions', 'notes'}, {'positions', 'notes', 'views'}):
        raise ValueError('Layout requires positions, notes and optional views')
    result = validate_canvas({key: layout[key] for key in ('positions', 'notes')})
    if 'views' in layout:
        views = layout['views']
        if not isinstance(views, list) or len(views) > 100:
            raise ValueError('Layout supports up to 100 named worksheets')
        normalized, ids, names = [], set(), {'all workflows'}
        for view in views:
            if not isinstance(view, dict) or set(view) != {'id', 'name', 'workflowIds', 'positions', 'notes'}:
                raise ValueError('Worksheets require id, name, workflowIds, positions and notes')
            key = identifier(view['id'])
            name = view['name'].strip() if isinstance(view['name'], str) else ''
            if not key.startswith('view:') or key in ids:
                raise ValueError('Worksheet IDs must be unique and start with view:')
            if not 1 <= len(name) <= 80 or name.casefold() in names:
                raise ValueError('Worksheet names must be unique and contain 1–80 characters')
            members = view['workflowIds']
            if not isinstance(members, list) or len(members) > 10000:
                raise ValueError('Worksheets support up to 10000 workflows')
            members = [identifier(member) for member in members]
            if len(set(members)) != len(members):
                raise ValueError('Worksheet workflows must be unique')
            canvas = validate_canvas({field: view[field] for field in ('positions', 'notes')})
            if set(canvas['positions']) - set(members):
                raise ValueError('Worksheet positions must belong to workflows in that worksheet')
            normalized.append(dict(id=key, name=name, workflowIds=members, **canvas))
            ids.add(key); names.add(name.casefold())
        result['views'] = normalized
    if len(json.dumps(result).encode()) > 2000000:
        raise ValueError('Layout is too large')
    return revision, result


def validate_canvas(layout):
    positions, notes = layout['positions'], layout['notes']
    if not isinstance(positions, dict) or len(positions) > 10000 or not isinstance(notes, list) or len(notes) > 1000:
        raise ValueError('Layout supports up to 10000 objects and 1000 notes')
    positions = {identifier(key): position(value) for key, value in positions.items()}
    normalized, ids = [], set()
    for note in notes:
        if not isinstance(note, dict) or set(note) != {'id', 'position', 'width', 'height', 'text', 'color'}:
            raise ValueError('Notes require id, position, width, height, text and color')
        key = identifier(note['id'])
        if not key.startswith('note:') or key in ids or key in positions:
            raise ValueError('Note IDs must be unique and start with note:')
        if not isinstance(note['text'], str) or not note['text'].strip() or len(note['text']) > 10000:
            raise ValueError('Note text must contain 1–10000 characters')
        if not isinstance(note['color'], str) or note['color'] not in COLORS:
            raise ValueError('Choose a green, yellow, blue or red note color')
        normalized.append(dict(id=key, position=position(note['position']), width=number(note['width'], 240, 100000),
                               height=number(note['height'], 160, 100000), text=note['text'], color=note['color']))
        ids.add(key)
    return dict(positions=positions, notes=normalized)


def _parameters():
    # A separate instance keeps UI data out of DEFAULT environment/settings rows.
    return dict(instance=config.ORCHESTRATION_NAMESPACE, key='DEPENDENCY_CANVAS_LAYOUT')


def read_snowflake():
    row = sf.query_one_service(f'''SELECT PARAMETER_VALUE FROM {config.T_APPLICATION_PARAMETERS}
        WHERE INSTANCE_NAME=%(instance)s AND PARAMETER_GROUP='SYSTEM' AND PARAMETER_KEY=%(key)s''', _parameters())
    return dict(ok=True, **json.loads(row['PARAMETER_VALUE'])) if row else empty()


def save_snowflake(body, actor=None):
    revision, layout = validate(body)
    sf.execute_service('BEGIN')
    try:
        # Reuse the configuration writers' transaction lock, including first save.
        from orchestration_configuration import lock_configuration
        lock_configuration()
        current = read_snowflake()
        if current['revision'] != revision:
            raise LayoutConflict(CONFLICT_MESSAGE)
        preserve_views(current['layout'], layout)
        result = dict(ok=True, revision=revision + 1, layout=layout)
        if actor:
            result['updated_by'] = str(actor)[:256]
        params = dict(_parameters(), value=json.dumps({key: value for key, value in result.items() if key != 'ok'}))
        if revision:
            sf.execute_service(f'''UPDATE {config.T_APPLICATION_PARAMETERS}
                SET PARAMETER_VALUE=%(value)s, UPDATED_DTTM=SYSDATE(), UPDATED_BY=CURRENT_USER()
                WHERE INSTANCE_NAME=%(instance)s AND PARAMETER_GROUP='SYSTEM' AND PARAMETER_KEY=%(key)s''', params)
        else:
            sf.execute_service(f'''INSERT INTO {config.T_APPLICATION_PARAMETERS}
                (INSTANCE_NAME, PARAMETER_GROUP, PARAMETER_KEY, PARAMETER_VALUE, VALUE_TYPE, DESCRIPTION)
                VALUES (%(instance)s, 'SYSTEM', %(key)s, %(value)s, 'JSON', 'Shared dependency canvas layout')''', params)
        sf.execute_service('COMMIT')
        return result
    except Exception:
        sf.execute_service('ROLLBACK')
        raise


def preserve_views(current, incoming):
    if current.get('views') and 'views' not in incoming:
        raise LayoutConflict('This shared layout contains named worksheets. Refresh the app before saving again.')
