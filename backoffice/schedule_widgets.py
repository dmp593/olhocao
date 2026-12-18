from django import forms


class ScheduleCheckboxes(forms.CheckboxSelectMultiple):
    template_name = "backoffice/widgets/schedule_checkboxes.html"
    option_template_name = "backoffice/widgets/schedule_checkbox.html"


class ScheduleLevelCheckboxes(ScheduleCheckboxes):
    template_name = "backoffice/widgets/schedule_level_checkboxes.html"

    def optgroups(self, name, value, attrs=None):
        groups = {}
        for _, options, _index in super().optgroups(name, value, attrs):
            for option in options:
                level = option["value"].instance
                type_id = level.catalog_type_id
                option["catalog_type_id"] = type_id
                if type_id not in groups:
                    groups[type_id] = (level.catalog_type.name, [], len(groups))
                groups[type_id][1].append(option)
        return list(groups.values())
