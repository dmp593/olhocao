from django import forms


class PrivateImageInput(forms.ClearableFileInput):
    template_name = "ui/widgets/private_image.html"
    initial_url = ""

    def is_initial(self, value):
        return bool(value and self.initial_url)

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context["widget"]["initial_url"] = self.initial_url
        return context
