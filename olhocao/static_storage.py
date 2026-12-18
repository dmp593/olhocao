import os

from django.contrib.staticfiles import finders
from django.contrib.staticfiles.storage import StaticFilesStorage
from django.core.exceptions import SuspiciousFileOperation


class DevelopmentStaticFilesStorage(StaticFilesStorage):
    """Version local styles, scripts and service images from their source files."""

    def url(self, name):
        url = super().url(name)
        path = str(name).replace("\\", "/").lstrip("/")
        if not (
            path.startswith(("css/", "js/"))
            or (path.startswith("images/services/") and path.endswith(".webp"))
        ):
            return url

        try:
            source_path = finders.find(path)
            if source_path:
                source_stat = os.stat(source_path)
                return f"{url}?v={source_stat.st_mtime_ns:x}-{source_stat.st_size:x}"
        except (OSError, SuspiciousFileOperation):
            # The asset may be replaced during a rebuild or unavailable to a finder.
            pass
        return url
