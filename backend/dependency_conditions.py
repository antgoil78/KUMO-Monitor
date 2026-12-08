"""Named parent outcome conditions shared by configuration and execution."""

OUTCOME_FIELDS = ('success', 'warning', 'error')
CONDITION_RULES = {
    'OnSuccess': (True, False, False),
    'OnSuccessOrWarning': (True, True, False),
    'OnError': (False, False, True),
    'OnErrorOrWarning': (False, True, True),
    'Unconditional': (None, None, None),
}


def condition_from_flags(rule):
    accepted = tuple(rule.get(field) is not False for field in OUTCOME_FIELDS)
    return next((name for name, flags in CONDITION_RULES.items()
                 if accepted == tuple(value is not False for value in flags)), None)


def normalize_condition(rule, defaults=(None, None, None)):
    """Accept named rules or legacy flags without rewriting custom combinations.

    A request carrying both representations must agree about accepted outcomes.
    Nullable legacy flags retain their original values when they agree.
    """
    condition = rule.get('condition')
    if condition is not None:
        if not isinstance(condition, str) or condition not in CONDITION_RULES:
            raise ValueError('Condition must be OnSuccess, OnSuccessOrWarning, OnError, OnErrorOrWarning or Unconditional')
        defaults = CONDITION_RULES[condition]
    flags = {field: rule.get(field, default) for field, default in zip(OUTCOME_FIELDS, defaults)}
    if any(value is not None and type(value) is not bool for value in flags.values()):
        raise ValueError('Outcome rule flags must be true, false or null')
    if condition is not None and condition_from_flags(flags) != condition:
        raise ValueError('Condition and outcome flags disagree')
    return dict(flags, condition=condition_from_flags(flags))


def accepts_outcome(state, rule):
    if rule.get('allow', True) is False:
        return False
    field = {'SUCCESS': 'success', 'WARNING': 'warning', 'FAILED': 'error', 'ERROR': 'error'}.get(state)
    if field is None:
        return False
    condition = rule.get('condition')
    if condition is not None:
        if not isinstance(condition, str) or condition not in CONDITION_RULES:
            return False
        return CONDITION_RULES[condition][OUTCOME_FIELDS.index(field)] is not False
    # Frozen executions and unsupported custom combinations keep legacy semantics.
    return rule.get(field) is not False
