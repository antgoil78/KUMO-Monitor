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
    if not isinstance(layout, dict) or set(layout) != {'positions', 'notes'}:
        raise ValueError('Layout requires positions and notes')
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
    result = dict(positions=positions, notes=normalized)
    if len(json.dumps(result).encode()) > 2000000:
        raise ValueError('Layout is too large')
    return revision, result


def _parameters():
    # A separate instance keeps UI data out of DEFAULT environment/settings rows.
    return dict(instance=config.ORCHESTRATION_NAMESPACE, key='DEPENDENCY_CANVAS_LAYOUT')


def read_snowflake():
    row = sf.query_one_service(f'''SELECT PARAMETER_VALUE FROM {config.T_APPLICATION_PARAMETERS}
        WHERE INSTANCE_NAME=%(instance)s AND PARAMETER_GROUP='SYSTEM' AND PARAMETER_KEY=%(key)s''', _parameters())
    return dict(ok=True, **json.loads(row['PARAMETER_VALUE'])) if row else empty()


def save_snowflake(body):
    revision, layout = validate(body)
    sf.execute_service('BEGIN')
    try:
        # Reuse the configuration writers' transaction lock, including first save.
        from orchestration_configuration import lock_configuration
        lock_configuration()
        current = read_snowflake()
        if current['revision'] != revision:
            raise LayoutConflict(CONFLICT_MESSAGE)
        result = dict(ok=True, revision=revision + 1, layout=layout)
        params = dict(_parameters(), value=json.dumps(dict(revision=result['revision'], layout=layout)))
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
