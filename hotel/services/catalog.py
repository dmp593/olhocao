import hashlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from hotel.models import (
    CatalogItem,
    CatalogItemOrigin,
    CatalogItemType,
    CatalogSyncStatus,
)
from olhocao.integrations.toconline import toconline_gateway

logger = logging.getLogger(__name__)

MAX_CATALOG_PRICE = Decimal("9999999999.99")
CATALOG_PUBLICATION_UNCERTAIN = "Check the reserved code in TOConline and synchronize again."


class CatalogSyncError(RuntimeError):
    pass


@dataclass(frozen=True)
class CatalogSyncResult:
    created: int
    updated: int
    deactivated: int
    published: int = 0
    diverged: int = 0


class TocOnlineCatalogSynchronizer:
    """Publish the website catalog and safely reconcile older TOConline imports."""

    def __init__(self, client=toconline_gateway):
        self.client = client

    def synchronize(self) -> CatalogSyncResult:
        started_at = timezone.now()
        families = self.client.list_item_families()
        services = self.client.list_services()
        products = self.client.list_products()
        batches = (
            (CatalogItemType.SERVICE, services),
            (CatalogItemType.PRODUCT, products),
        )
        self._require_complete_collections(batches)
        family_names = {
            str(family["id"]): family.get("attributes", {}).get("name", "")
            for family in families
            if family.get("id") is not None
        }
        now = timezone.now()
        snapshots = self._validated_snapshots(batches, family_names=family_names, seen_at=now)
        created = 0
        updated = 0
        diverged = 0
        seen_keys = set()

        with transaction.atomic():
            for item_type, remote_items in snapshots:
                for remote_values, original_code in remote_items:
                    remote_id = remote_values.pop("toconline_id")
                    key = (item_type, remote_id)
                    seen_keys.add(key)
                    catalog = CatalogItem.objects.select_for_update()
                    item = catalog.filter(
                        toconline_type=item_type,
                        toconline_id=remote_id,
                    ).first()
                    remote_fingerprint = self._remote_fingerprint(item_type, remote_values)
                    if item is None and remote_values["item_code"]:
                        candidates = list(
                            catalog.filter(
                                origin=CatalogItemOrigin.WEBSITE,
                                toconline_type=item_type,
                                item_code__iexact=remote_values["item_code"],
                            ).filter(Q(toconline_id__isnull=True) | Q(toconline_id=""))[:2]
                        )
                        if len(candidates) > 1:
                            raise CatalogSyncError("A remote code matches multiple local items.")
                        if candidates:
                            (candidate,) = candidates
                            if (
                                not self._uses_reserved_code(candidate)
                                or original_code != candidate.item_code
                                or remote_fingerprint != self._local_fingerprint(candidate)
                                or (
                                    not candidate.publication_started_at
                                    and candidate.newer_versions.exists()
                                )
                            ):
                                self._mark_code_conflict(candidate)
                                diverged += 1
                                continue
                            item = candidate
                    if item is None:
                        CatalogItem.objects.create(
                            toconline_id=remote_id,
                            toconline_type=item_type,
                            origin=CatalogItemOrigin.TOCONLINE,
                            sync_status=CatalogSyncStatus.SYNCED,
                            remote_fingerprint=remote_fingerprint,
                            synced_at=now,
                            **remote_values,
                        )
                        created += 1
                        continue

                    superseded = item.newer_versions.exists()
                    if item.origin == CatalogItemOrigin.WEBSITE or superseded:
                        if superseded:
                            item.is_active = False
                            item.is_public = False
                        item.toconline_id = remote_id
                        item.last_seen_at = now
                        item.remote_deleted_at = None
                        item.remote_fingerprint = remote_fingerprint
                        if remote_fingerprint == self._local_fingerprint(item):
                            item.sync_status = CatalogSyncStatus.SYNCED
                            item.sync_error = ""
                            item.synced_at = now
                        else:
                            item.sync_status = CatalogSyncStatus.DIVERGED
                            item.sync_error = (
                                "TOConline commercial data differs from the local fiscal version."
                            )
                            diverged += 1
                        item.save()
                        continue

                    for field_name, value in remote_values.items():
                        setattr(item, field_name, value)
                    item.remote_fingerprint = remote_fingerprint
                    item.sync_status = CatalogSyncStatus.SYNCED
                    item.sync_error = ""
                    item.synced_at = now
                    item.save()
                    updated += 1

            deactivated = self._mark_missing_remote_items(seen_keys, now, started_at=started_at)

        published = 0
        pending_items = (
            CatalogItem.objects.filter(origin=CatalogItemOrigin.WEBSITE)
            .filter(Q(toconline_id__isnull=True) | Q(toconline_id=""))
            .filter(
                Q(
                    newer_versions__isnull=True,
                    sync_status__in=(CatalogSyncStatus.PENDING, CatalogSyncStatus.FAILED),
                )
                | Q(publication_started_at__isnull=False)
            )
            .distinct()
        )
        for item in pending_items.iterator():
            try:
                published_item = self.publish_item(item)
            except Exception as exc:
                logger.warning(
                    "TOConline catalog publication remains pending",
                    extra={"catalog_item_id": item.pk, "error_type": type(exc).__name__},
                )
                continue
            if published_item.sync_status == CatalogSyncStatus.SYNCED:
                published += 1

        return CatalogSyncResult(
            created=created,
            updated=updated,
            deactivated=deactivated,
            published=published,
            diverged=diverged,
        )

    @staticmethod
    def _require_complete_collections(batches):
        mapped = CatalogItem.objects.filter(toconline_id__gt="")
        if all(not records for _, records in batches) and mapped.exists():
            raise CatalogSyncError(
                "TOConline returned an empty catalog; existing mappings were left untouched."
            )
        for item_type, records in batches:
            if not records and mapped.filter(toconline_type=item_type, is_active=True).exists():
                raise CatalogSyncError(
                    f"TOConline returned no {item_type.lower()} items although active mappings "
                    "exist; the catalog was left untouched."
                )

    def _validated_snapshots(self, batches, *, family_names, seen_at):
        snapshots = []
        for item_type, records in batches:
            values = []
            seen_reserved_codes = set()
            for resource in records:
                remote_id = self._remote_id(resource)
                try:
                    item = self._catalog_values(
                        resource, item_type=item_type, family_names=family_names, seen_at=seen_at
                    )
                    code = item["item_code"].casefold()
                    if code.startswith("oc-"):
                        if code in seen_reserved_codes:
                            raise CatalogSyncError("TOConline returned a duplicate reserved code.")
                        seen_reserved_codes.add(code)
                except CatalogSyncError as exc:
                    CatalogItem.objects.filter(
                        toconline_type=item_type, toconline_id=remote_id
                    ).filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lte=seen_at)).update(
                        sync_status=CatalogSyncStatus.FAILED,
                        sync_error=str(exc),
                        sync_attempted_at=seen_at,
                    )
                    raise
                values.append((item, resource["attributes"].get("item_code")))
            snapshots.append((item_type, values))
        return snapshots

    def publish_item(self, item):
        attempted_at = timezone.now()
        locked = None
        try:
            with transaction.atomic(durable=True):
                locked = CatalogItem.objects.select_for_update().get(pk=item.pk)
                if locked.origin != CatalogItemOrigin.WEBSITE:
                    raise CatalogSyncError("Only website-managed catalog items can be published.")
                if locked.toconline_id:
                    return locked
                if not self._uses_reserved_code(locked):
                    raise CatalogSyncError(
                        "Website-managed catalog items require a reserved OC code."
                    )
                if not locked.publication_started_at and locked.newer_versions.exists():
                    raise CatalogSyncError("A superseded catalog item cannot be published.")

                resource = self.client.find_catalog_item(
                    locked.toconline_type,
                    item_code=locked.item_code,
                )
                if resource is not None:
                    return self._reconcile_publication(locked, resource, attempted_at)
                if locked.publication_started_at or locked.sync_status not in (
                    CatalogSyncStatus.PENDING,
                    CatalogSyncStatus.FAILED,
                ):
                    return locked

                item_type = locked.toconline_type
                payload = {
                    "item_code": locked.item_code,
                    "item_description": locked.name,
                    "sales_price": float(locked.unit_price_eur),
                    "sales_price_includes_vat": True,
                    "tax_code": locked.tax_code,
                }
                locked.publication_started_at = timezone.now()
                locked.sync_attempted_at = attempted_at
                locked.sync_status = CatalogSyncStatus.UNCERTAIN
                locked.sync_error = CATALOG_PUBLICATION_UNCERTAIN
                locked.save(
                    update_fields=(
                        "publication_started_at",
                        "sync_attempted_at",
                        "sync_status",
                        "sync_error",
                        "updated_at",
                    )
                )

            resource = self.client.create_catalog_item(item_type, **payload)
            with transaction.atomic():
                locked = CatalogItem.objects.select_for_update().get(pk=item.pk)
                return self._reconcile_publication(locked, resource, attempted_at)
        except Exception as exc:
            if locked is not None:
                CatalogItem.objects.filter(
                    pk=item.pk,
                    origin=CatalogItemOrigin.WEBSITE,
                    publication_started_at__isnull=True,
                    sync_status__in=(CatalogSyncStatus.PENDING, CatalogSyncStatus.FAILED),
                ).filter(Q(toconline_id__isnull=True) | Q(toconline_id="")).filter(
                    Q(sync_attempted_at__isnull=True) | Q(sync_attempted_at__lte=attempted_at)
                ).update(
                    sync_status=CatalogSyncStatus.FAILED,
                    sync_error=(
                        str(exc)
                        if isinstance(exc, CatalogSyncError)
                        else f"{type(exc).__name__}: TOConline catalog lookup failed."
                    ),
                    sync_attempted_at=attempted_at,
                )
            raise

    def _reconcile_publication(self, locked, resource, attempted_at):
        if locked.toconline_id:
            if self._remote_id(resource) != locked.toconline_id:
                raise CatalogSyncError("TOConline returned a different id for a reconciled code.")
            return locked
        now = timezone.now()
        remote = self._catalog_values(
            resource, item_type=locked.toconline_type, family_names={}, seen_at=now
        )
        remote_fingerprint = self._remote_fingerprint(locked.toconline_type, remote)
        locked.sync_attempted_at = max(locked.sync_attempted_at or attempted_at, attempted_at)
        if resource["attributes"].get(
            "item_code"
        ) != locked.item_code or remote_fingerprint != self._local_fingerprint(locked):
            self._mark_code_conflict(locked)
            return locked
        locked.toconline_id = remote["toconline_id"]
        locked.remote_fingerprint = remote_fingerprint
        locked.last_seen_at = now
        locked.remote_deleted_at = None
        locked.sync_status = CatalogSyncStatus.SYNCED
        locked.sync_error = ""
        locked.synced_at = now
        if locked.newer_versions.exists():
            locked.is_active = False
            locked.is_public = False
        locked.save()
        return locked

    @staticmethod
    def _mark_code_conflict(item):
        item.sync_status = CatalogSyncStatus.DIVERGED
        item.sync_error = (
            "The remote catalog item shares a local code but its fiscal identity does not match."
        )
        item.save(update_fields=("sync_status", "sync_error", "sync_attempted_at", "updated_at"))

    @staticmethod
    def _uses_reserved_code(item):
        prefix = "OC-S-" if item.toconline_type == CatalogItemType.SERVICE else "OC-P-"
        return item.item_code.startswith(prefix) and len(item.item_code) > len(prefix)

    @staticmethod
    def managed_item_code(item):
        type_marker = "S" if item.toconline_type == CatalogItemType.SERVICE else "P"
        return f"OC-{type_marker}-{item.pk:08d}"

    def _mark_missing_remote_items(self, seen_keys, now, *, started_at):
        missing_count = 0
        candidates = (
            CatalogItem.objects.select_for_update()
            .filter(toconline_id__gt="")
            .filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lte=started_at))
        )
        for item in candidates:
            if (item.toconline_type, item.toconline_id) in seen_keys:
                continue
            item.remote_deleted_at = now
            item.sync_status = CatalogSyncStatus.DIVERGED
            if item.origin == CatalogItemOrigin.WEBSITE:
                item.sync_error = "The website-managed item is missing from TOConline."
            else:
                item.is_active = False
                item.sync_error = "The imported item is no longer available in TOConline."
            item.save()
            missing_count += 1
        return missing_count

    @staticmethod
    def _remote_id(remote_item):
        value = remote_item.get("id") if isinstance(remote_item, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise CatalogSyncError("TOConline returned an item without an id.")
        return str(value).strip()

    def _catalog_values(self, remote_item, *, item_type, family_names, seen_at):
        remote_id = self._remote_id(remote_item)
        expected_type = "services" if item_type == CatalogItemType.SERVICE else "products"
        if remote_item.get("type") not in (None, expected_type):
            raise CatalogSyncError(f"TOConline item {remote_id} belongs to another catalog type.")
        attributes = remote_item.get("attributes")
        if not isinstance(attributes, Mapping):
            raise CatalogSyncError(f"TOConline item {remote_id} has invalid attributes.")
        name = str(attributes.get("item_description") or "").strip()
        if not name:
            raise CatalogSyncError(f"TOConline item {remote_id} has no item_description.")
        is_active = attributes.get("is_active", True)
        if not isinstance(is_active, bool):
            raise CatalogSyncError(f"TOConline item {remote_id} has an invalid active status.")
        family_id = self._family_id(remote_item)
        return {
            "toconline_id": remote_id,
            "item_code": str(attributes.get("item_code") or "").strip(),
            "name": name,
            "description": str(attributes.get("notes") or "").strip(),
            "family_id": family_id,
            "family_name": family_names.get(family_id, ""),
            "unit_price_eur": self._payable_price(attributes, remote_id),
            "tax_code": str(
                attributes.get("applied_tax_code") or attributes.get("tax_code") or ""
            ).strip(),
            "currency": "EUR",
            "is_active": is_active,
            "last_seen_at": seen_at,
            "remote_deleted_at": None,
        }

    @staticmethod
    def _family_id(remote_item):
        relationships = remote_item.get("relationships") or {}
        relationship = (relationships.get("item_families") or {}).get("data")
        if isinstance(relationship, list):
            relationship = relationship[0] if relationship else None
        if not relationship:
            return ""
        return str(relationship.get("id") or "")

    @staticmethod
    def _payable_price(attributes, remote_id):
        includes_vat = attributes.get("sales_price_includes_vat")
        if not isinstance(includes_vat, bool):
            raise CatalogSyncError(f"TOConline item {remote_id} has no valid VAT price flag.")
        price_field = "sales_price" if includes_vat else "sales_price_vat_display"
        price = attributes.get(price_field)
        try:
            if isinstance(price, bool) or not isinstance(price, (Decimal, int, float, str)):
                raise InvalidOperation
            amount = Decimal(str(price))
            if not amount.is_finite() or amount < 0:
                raise InvalidOperation
            amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if amount > MAX_CATALOG_PRICE:
                raise InvalidOperation
        except InvalidOperation:
            raise CatalogSyncError(
                f"TOConline item {remote_id} has missing or invalid VAT-inclusive {price_field}."
            ) from None
        return amount

    @staticmethod
    def _fingerprint(values):
        return hashlib.sha256(
            json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def _remote_fingerprint(self, item_type, values):
        return self._fingerprint(
            {
                "type": item_type,
                "item_code": str(values.get("item_code") or "").strip(),
                "name": str(values.get("name") or "").strip(),
                "price": format(Decimal(values.get("unit_price_eur") or 0), ".2f"),
                "tax_code": str(values.get("tax_code") or "").strip(),
            }
        )

    def _local_fingerprint(self, item):
        return self._remote_fingerprint(
            item.toconline_type,
            {
                "item_code": item.item_code,
                "name": item.name,
                "unit_price_eur": item.unit_price_eur,
                "tax_code": item.tax_code,
            },
        )


def catalog_version_history(item):
    """Return every fiscal version connected to an item, newest first."""
    root = item
    seen_ids = set()
    while root.supersedes_id and root.pk not in seen_ids:
        seen_ids.add(root.pk)
        root = root.supersedes

    versions = []
    pending = [root]
    seen_ids.clear()
    while pending:
        version = pending.pop()
        if version.pk in seen_ids:
            continue
        seen_ids.add(version.pk)
        versions.append(version)
        pending.extend(version.newer_versions.all())

    return sorted(versions, key=lambda version: (version.created_at, version.pk), reverse=True)
