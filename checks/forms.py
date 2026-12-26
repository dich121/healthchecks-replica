from django import forms

from .models import Channel, Check, Project


class ProjectForm(forms.ModelForm):
    class Meta:
        model = Project
        fields = ("name",)

    def clean_name(self):
        name = self.cleaned_data["name"]
        if Project.objects.filter(owner=self.instance.owner, name=name).exists():
            raise forms.ValidationError("你已创建同名项目。")
        return name


class CheckForm(forms.ModelForm):
    class Meta:
        model = Check
        fields = ("name", "cron", "period", "grace")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and self.data.get("cron", "").strip():
            self.fields["period"].disabled = True


class ChannelForm(forms.ModelForm):
    class Meta:
        model = Channel
        fields = ("name", "target", "kind", "email", "webhook", "signing_secret", "enabled")
        labels = {"target": "通知范围"}
        help_texts = {"target": ""}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        target = self.fields["target"]
        target.queryset = self.instance.project.check_set.order_by("name")
        target.empty_label = "整个项目"
        self.fields["kind"].choices = Channel.Kind.choices
