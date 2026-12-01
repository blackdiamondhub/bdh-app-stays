from django.apps import AppConfig


class StaysConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "stays"

    def ready(self):
        from . import worker

        if worker.should_start():
            worker.start()
