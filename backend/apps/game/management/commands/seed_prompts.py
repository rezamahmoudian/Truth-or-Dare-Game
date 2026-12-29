from django.core.management.base import BaseCommand

from apps.game.models import Prompt, PromptReviewStatus
from apps.game.prompt_bank import PENDING_PROMPTS, PROMPTS


class Command(BaseCommand):
    help = "Load the starter bank and backfill missing stages without overriding moderation."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--update",
            action="store_true",
            help="Also refresh category/intensity on prompts that already exist.",
        )

    def handle(self, *args, **options) -> None:
        created = updated = 0

        banks = (
            (PROMPTS, PromptReviewStatus.APPROVED, True),
            (PENDING_PROMPTS, PromptReviewStatus.PENDING, False),
        )
        for bank, review_status, is_active in banks:
            for prompt_type, category, intensity, stage, text in bank:
                defaults = {
                    "type": prompt_type,
                    "stage": stage,
                    "category": category,
                    "intensity": intensity,
                    "review_status": review_status,
                    "is_active": is_active,
                }
                # Keyed on text so re-running never duplicates, and so a
                # prompt deactivated by a moderator is not silently resurrected.
                prompt, was_created = Prompt.objects.get_or_create(
                    text=text, defaults=defaults
                )
                if was_created:
                    created += 1
                else:
                    fields = ["type", "category", "intensity"] if options["update"] else []
                    if prompt.stage is None and not prompt.pack_id and prompt.source == "SEED":
                        fields.append("stage")
                    if fields:
                        for field in fields:
                            setattr(prompt, field, defaults[field])
                        prompt.save(update_fields=fields)
                        updated += 1

        total = Prompt.objects.filter(
            is_active=True, review_status=PromptReviewStatus.APPROVED
        ).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"{created} added, {updated} updated — {total} approved active prompts"
            )
        )
