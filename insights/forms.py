from django import forms

from ledger.models import Category, FlowKind
from ledger.services.review import SETTABLE_KINDS

ACTIONS = ("set_category", "pair_with", "set_kind", "confirm", "dismiss")
KIND_CHOICES = [(k.value, k.label) for k in FlowKind if k.value in SETTABLE_KINDS]


class ReviewActionForm(forms.Form):
    """One POST from the review inbox: which item, which action, and that action's input.

    The form only checks the shape of the input. Whether the action fits the item, and
    whether the values make sense for it, is `resolve`'s call.
    """

    item_id = forms.CharField(max_length=40)
    action = forms.ChoiceField(choices=[(a, a) for a in ACTIONS])
    category = forms.ModelChoiceField(queryset=Category.objects.all(), required=False)
    apply_to_similar = forms.BooleanField(required=False)
    other_id = forms.IntegerField(required=False, min_value=1, label="Pair with transaction id")
    kind = forms.ChoiceField(choices=KIND_CHOICES, required=False)

    def params(self) -> dict[str, object]:
        """The keyword arguments `resolve` takes for the chosen action."""
        data = self.cleaned_data
        action = data["action"]
        params: dict[str, object] = {}
        if action == "set_category":
            if data["category"] is not None:
                params["category_id"] = data["category"].pk
            params["apply_to_similar"] = data["apply_to_similar"]
        elif action == "pair_with" and data["other_id"] is not None:
            params["other_id"] = data["other_id"]
        elif action == "set_kind" and data["kind"]:
            params["kind"] = data["kind"]
        return params
