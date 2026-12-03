from django.core.management.base import BaseCommand

from apps.accounts.services import initialize_existing_student_eligibility


class Command(BaseCommand):
    help = (
        "Safely initialize outstanding fee amount (0.00) and disciplinary hold status (Inactive) "
        "for existing students lacking prior authoritative data without overwriting existing dues or holds."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview initialization counts and preserved exceptions without modifying the database.",
        )
        parser.add_argument(
            "--no-notify",
            action="store_true",
            help="Skip dispatching batch Dean oversight notifications.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        notify_dean = not bool(options.get("no_notify"))

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN: Inspecting existing student eligibility records..."))
        else:
            self.stdout.write(self.style.MIGRATE_HEADING("Initializing existing student fee & disciplinary records..."))

        summary = initialize_existing_student_eligibility(
            acting_user=None,
            dry_run=dry_run,
            notify_dean=notify_dean,
        )

        self.stdout.write(f"Total students scanned: {summary['total_students_scanned']}")
        self.stdout.write(f"Students initialized: {summary['students_initialized']}")
        self.stdout.write(f"  - Fee status initialized (0.00): {summary['fees_initialized']}")
        self.stdout.write(f"  - Disciplinary hold initialized (Inactive): {summary['holds_initialized']}")
        self.stdout.write(f"Already initialized (unchanged): {summary['already_initialized']}")
        self.stdout.write(f"Preserved exceptions (existing dues > 0 or active hold): {summary['preserved_exception_count']}")

        for exc in summary["preserved_exceptions"]:
            hold_label = "Active" if exc["disciplinary_hold_active"] else (
                "Inactive" if exc["disciplinary_hold_active"] is False else "uninitialized"
            )
            self.stdout.write(
                f"  [PRESERVED] {exc['full_name']} ({exc['registration_number'] or exc['email']}): "
                f"Fees={exc['outstanding_fee_amount']}, Disciplinary Hold={hold_label}"
            )

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN complete. Zero database modifications were written."))
        else:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Initialization complete (Batch ID: {summary['batch_id']})."
                )
            )
