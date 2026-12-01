"""Finds every model field guarded by `validate_currency_code`.

The currency tests, in `make check` and on staging, check their field lists against this,
so a currency field added to a model can't go untested. It lives under `tests/acceptance`
because that is the only part of `tests/` the image ships.
"""


def currency_fields() -> list[tuple[str, str, str]]:
    """(app label, model name, field name) for each field whose validators include
    `validate_currency_code`, sorted. Needs Django set up."""
    from django.apps import apps

    from spending.validators import validate_currency_code

    return sorted(
        (model._meta.app_label, model.__name__, field.name)
        for model in apps.get_models()
        for field in model._meta.concrete_fields
        if validate_currency_code in field.validators
    )
