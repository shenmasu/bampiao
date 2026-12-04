"""Calendar used by the cloud business day and scheduled operations."""

from datetime import timedelta, timezone

# Preserve the fixed UTC+8 contract without relying on host timezone data.
SHANGHAI_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")
