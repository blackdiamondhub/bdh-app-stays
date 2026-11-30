import uuid

from django.db import models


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

    class Meta:
        ordering = ["arrival"]

    def __str__(self):
        return f"{self.guest} ({self.arrival:%Y-%m-%d})"
