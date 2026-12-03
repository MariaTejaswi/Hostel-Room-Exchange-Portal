from django import forms

from apps.hostels.models import (
    Bed,
    Block,
    Floor,
    Hostel,
    OperationalStatus,
    Room,
)

from .models import ExchangeRequest


class ExchangeReportFilterForm(forms.Form):
    """Validated, role-scoped filters shared by every M7 report section."""

    start_date = forms.DateField(
        label="Start date",
        widget=forms.DateInput(
            attrs={
                "type": "date",
                "class": "form-input w-full text-xs rounded-lg border border-slate-300",
            }
        ),
    )
    end_date = forms.DateField(
        label="End date",
        widget=forms.DateInput(
            attrs={
                "type": "date",
                "class": "form-input w-full text-xs rounded-lg border border-slate-300",
            }
        ),
    )
    hostel = forms.ModelChoiceField(
        label="Source hostel",
        queryset=Hostel.objects.none(),
        required=False,
        empty_label="All authorized hostels",
        widget=forms.Select(
            attrs={
                "class": "form-select w-full text-xs rounded-lg border border-slate-300",
            }
        ),
    )

    def __init__(self, *args, allowed_hostels=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["hostel"].queryset = (
            allowed_hostels if allowed_hostels is not None else Hostel.objects.none()
        )

    def clean(self):
        cleaned_data = super().clean()
        start_date = cleaned_data.get("start_date")
        end_date = cleaned_data.get("end_date")
        if start_date and end_date and end_date < start_date:
            self.add_error("end_date", "End date must be on or after the start date.")
        return cleaned_data


class ExchangeRequestForm(forms.ModelForm):
    direct_invitation = forms.BooleanField(
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-checkbox"}),
    )

    class Meta:
        model = ExchangeRequest
        fields = [
            "preferred_bed",
            "preferred_hostel",
            "preferred_block",
            "preferred_floor",
            "preferred_room_type",
            "preferred_occupancy_category",
            "preferred_accessibility_attributes",
            "reason",
        ]
        widgets = {
            "preferred_bed": forms.HiddenInput(),
            "preferred_hostel": forms.Select(attrs={"class": "form-select"}),
            "preferred_block": forms.Select(attrs={"class": "form-select"}),
            "preferred_floor": forms.Select(attrs={"class": "form-select"}),
            "preferred_room_type": forms.Select(attrs={"class": "form-select"}),
            "preferred_occupancy_category": forms.TextInput(
                attrs={"class": "form-input", "placeholder": "e.g. Standard, AC"}
            ),
            "preferred_accessibility_attributes": forms.TextInput(
                attrs={
                    "class": "form-input",
                    "placeholder": "e.g. Near elevator, wheelchair accessible",
                }
            ),
            "reason": forms.Textarea(
                attrs={
                    "class": "form-textarea",
                    "rows": 4,
                    "placeholder": "Explain why you are requesting an exchange.",
                }
            ),
        }

    def __init__(self, *args, student=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.student = student
        if student and student.institution_id:
            self.instance.institution = student.institution
        self.fields["preferred_hostel"].required = False
        self.fields["preferred_block"].required = False
        self.fields["preferred_floor"].required = False
        self.fields["preferred_room_type"].required = False
        self.fields["preferred_bed"].required = False

        institution = getattr(student, "institution", None)
        eligible_categories = [
            Hostel.ResidentCategory.MALE,
            Hostel.ResidentCategory.FEMALE,
        ]
        if student and student.residential_eligibility in eligible_categories:
            eligible_categories = [student.residential_eligibility]

        self.fields["preferred_bed"].queryset = Bed.objects.filter(
            is_active=True,
            operational_status=OperationalStatus.IN_SERVICE,
            room__is_active=True,
            room__operational_status=OperationalStatus.IN_SERVICE,
            room__floor__is_active=True,
            room__floor__block__is_active=True,
            room__floor__block__hostel__institution=institution,
            room__floor__block__hostel__status=Hostel.Status.ACTIVE,
            room__floor__block__hostel__resident_category__in=eligible_categories,
        ).select_related(
            "room__floor__block__hostel",
        ).order_by(
            "room__floor__block__hostel__name",
            "room__floor__block__name",
            "room__floor__floor_number",
            "room__room_number",
            "bed_label",
        )
        hostels_qs = Hostel.objects.filter(
            institution=institution,
            status=Hostel.Status.ACTIVE,
            resident_category__in=eligible_categories,
        ).order_by("name")
        blocks_qs = Block.objects.filter(
            hostel__institution=institution,
            hostel__status=Hostel.Status.ACTIVE,
            hostel__resident_category__in=eligible_categories,
            is_active=True,
        ).select_related("hostel").order_by("hostel__name", "name")
        floors_qs = Floor.objects.filter(
            block__hostel__institution=institution,
            block__hostel__status=Hostel.Status.ACTIVE,
            block__hostel__resident_category__in=eligible_categories,
            block__is_active=True,
            is_active=True,
        ).select_related("block__hostel").order_by(
            "block__hostel__name",
            "block__name",
            "floor_number",
        )

        self.fields["preferred_hostel"].queryset = hostels_qs
        self.fields["preferred_block"].queryset = blocks_qs
        self.fields["preferred_floor"].queryset = floors_qs
        self.eligible_hostels_cache = None

        if not self.is_bound:
            # Evaluate hostels once for both the form widget and _bed_browser_context,
            # avoiding redundant server-side cursors over all campus blocks/floors on GET.
            eligible_hostels = list(hostels_qs)
            self.eligible_hostels_cache = eligible_hostels
            self.fields["preferred_hostel"].choices = [
                ("", "---------"),
                *((str(h.pk), str(h)) for h in eligible_hostels),
            ]

            inst_hostel_id = getattr(self.instance, "preferred_hostel_id", None)
            if inst_hostel_id:
                scoped_blocks = list(blocks_qs.filter(hostel_id=inst_hostel_id))
                self.fields["preferred_block"].choices = [
                    ("", "---------"),
                    *((str(b.pk), str(b)) for b in scoped_blocks),
                ]
            else:
                self.fields["preferred_block"].choices = [("", "---------")]

            inst_block_id = getattr(self.instance, "preferred_block_id", None)
            if inst_block_id:
                scoped_floors = list(floors_qs.filter(block_id=inst_block_id))
                self.fields["preferred_floor"].choices = [
                    ("", "---------"),
                    *((str(f.pk), str(f)) for f in scoped_floors),
                ]
            else:
                self.fields["preferred_floor"].choices = [("", "---------")]

    def clean_reason(self):
        reason = self.cleaned_data.get("reason", "").strip()
        if len(reason) < 10:
            raise forms.ValidationError("Please provide at least 10 characters for the exchange reason.")
        return reason

    def clean(self):
        cleaned_data = super().clean()
        preferred_bed = cleaned_data.get("preferred_bed")
        hostel = cleaned_data.get("preferred_hostel")
        block = cleaned_data.get("preferred_block")
        floor = cleaned_data.get("preferred_floor")

        if preferred_bed:
            # Bed is authoritative: resolve destination relationships from database
            bed_hostel = preferred_bed.room.floor.block.hostel
            bed_block = preferred_bed.room.floor.block
            bed_floor = preferred_bed.room.floor

            cleaned_data["preferred_hostel"] = bed_hostel
            cleaned_data["preferred_block"] = bed_block
            cleaned_data["preferred_floor"] = bed_floor

            if not cleaned_data.get("preferred_room_type"):
                cleaned_data["preferred_room_type"] = preferred_bed.room.room_type
            if not cleaned_data.get("preferred_occupancy_category"):
                cleaned_data["preferred_occupancy_category"] = preferred_bed.room.occupancy_category or "Standard"
        else:
            # Preferences mode validation
            if hostel and block and block.hostel_id != hostel.id:
                self.add_error("preferred_block", "Select a block from the preferred hostel.")
            if block and floor and floor.block_id != block.id:
                self.add_error("preferred_floor", "Select a floor from the preferred block.")

        return cleaned_data


class ExchangePolicySettingsForm(forms.Form):
    """Configuration form for Hostel Administrators to update institution exchange policies."""

    cooling_off_days = forms.IntegerField(
        min_value=0,
        label="Cooling-off Period (Days)",
        help_text="Days a student must reside in their assigned room before becoming eligible for an exchange. Set to 0 to disable.",
        widget=forms.NumberInput(attrs={"class": "form-input", "min": "0"}),
    )
    request_validity_days = forms.IntegerField(
        min_value=1,
        label="Request Validity Window (Days)",
        help_text="Number of days before an open exchange request expires automatically.",
        widget=forms.NumberInput(attrs={"class": "form-input", "min": "1"}),
    )
    maximum_chain_length = forms.IntegerField(
        min_value=2,
        max_value=5,
        label="Maximum Chain Length",
        help_text=(
            "Largest exchange cycle the matcher may create (2-5 students). "
            "Direct two-person swaps remain supported at every allowed setting."
        ),
        widget=forms.NumberInput(attrs={"class": "form-input", "min": "2", "max": "5"}),
    )
    proposal_acceptance_window_hours = forms.IntegerField(
        min_value=1,
        required=False,
        label="Proposal Acceptance Window (Hours)",
        help_text="Hours all participants have to accept an activated proposal before it automatically expires. Kept distinct from request validity.",
        widget=forms.NumberInput(attrs={"class": "form-input", "min": "1"}),
    )
    require_fee_clearance = forms.BooleanField(
        required=False,
        label="Require Fee Clearance",
        help_text="Mandates verified fee clearance from institutional accounts before submitting an exchange request.",
        widget=forms.CheckboxInput(attrs={"class": "form-checkbox"}),
    )
    require_no_disciplinary_hold = forms.BooleanField(
        required=False,
        label="Require No Disciplinary Hold",
        help_text="Blocks exchange requests for students with active disciplinary holds.",
        widget=forms.CheckboxInput(attrs={"class": "form-checkbox"}),
    )

