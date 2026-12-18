from django import template
from django.forms import RadioSelect
from django.forms.utils import ErrorDict, ErrorList

register = template.Library()


@register.filter
def form_error_list(errors):
    """Keep legacy error lists and render dictionary errors without their keys."""
    if isinstance(errors, ErrorDict):
        messages = dict.fromkeys(message for group in errors.values() for message in group)
        return ErrorList(messages, renderer=errors.renderer)
    return errors


def input_id(field):
    widget = field.field.widget
    if field.field.disabled or widget.attrs.get("disabled"):
        return None
    if field.id_for_label:
        return field.id_for_label
    if isinstance(widget, RadioSelect):
        return next(
            (
                option.id_for_label
                for option in field
                if option.id_for_label
                and not option.data["attrs"].get("disabled")
                and not option.data["attrs"].get("hidden")
            ),
            None,
        )
    return None


@register.simple_tag
def form_error_summary(form):
    general = list(form.non_field_errors())
    fields = []
    linked_ids = set()
    for field in form:
        if not field.errors:
            continue
        if field.is_hidden or field.field.widget.attrs.get("hidden"):
            general.extend(field.errors)
            continue
        target = input_id(field)
        if target in linked_ids:
            target = None
        elif target:
            linked_ids.add(target)
        fields.append(
            {"label": field.label, "target": target, "errors": tuple(dict.fromkeys(field.errors))}
        )
    return {"general": tuple(dict.fromkeys(general)), "fields": fields}
