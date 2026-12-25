from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Install missing starter content without overwriting admin or moderator changes."

    @transaction.atomic
    def handle(self, *args, **options):
        call_command("seed_match_modes", missing_only=True, stdout=self.stdout)
        call_command("seed_prompts", stdout=self.stdout)
        call_command("seed_banned_words", stdout=self.stdout)
