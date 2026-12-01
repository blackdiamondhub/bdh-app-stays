import uuid

from django.db import models


class LiveManager(models.Manager):
    """Stays that aren't cancelled (every lookup but the engine's cleanup)."""

    def get_queryset(self):
        return super().get_queryset().filter(cancelled__isnull=True)


class Booking(models.Model):
    """One stay at the lodge (guests or the owners), entered on the Stays page.

    The ``id`` is the stay's permanent key: the hub and other apps see the
    same stay after its guest or dates are edited. Times are stored in UTC.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    guest = models.CharField(max_length=100)
    arrival = models.DateTimeField()
    checkout = models.DateTimeField()
    owner = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    # Set when the stay is cancelled while its door visitor or preheat still
    # needs undoing; the engine deletes the row once that's done.
    cancelled = models.DateTimeField(null=True, blank=True)

    # Door PIN and its UniFi Access visitor (see engine.py). The PIN is a
    # secret: never log it or put it in the hook, the share or an alert.
    pin = models.CharField(max_length=8, blank=True)
    pin_source = models.CharField(max_length=6, default="auto",
                                  choices=[("auto", "auto"), ("manual", "manual")])
    access_visitor_id = models.CharField(max_length=64, blank=True)
    access_status = models.CharField(max_length=12, blank=True)
    access_synced = models.CharField(max_length=32, blank=True)
    access_synced_pin = models.CharField(max_length=32, blank=True)
    last_error = models.TextField(blank=True)
    errors = models.JSONField(default=dict, blank=True)
    alerted = models.JSONField(default=list, blank=True)
    # bdl_modes requests made for this stay (preheat / vacation).
    modes = models.JSONField(default=dict, blank=True)

    objects = LiveManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["arrival"]
        base_manager_name = "all_objects"

    def __str__(self):
        return f"{self.guest} ({self.arrival:%Y-%m-%d})"
