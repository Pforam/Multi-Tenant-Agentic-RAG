import argparse
import asyncio
import csv
import io
import logging
import re
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from starlette.datastructures import Headers

from app.auth.session_store import AuthSessionData
from app.config import get_settings
from app.database.models import (
    Department,
    DocumentVersion,
    Employee,
    KnowledgeMetadata,
    Role,
    Tenant,
)
from app.database.session import (
    DbSecurityContext,
    create_engine_and_sessionmaker,
    get_scoped_session,
)
from app.logging_config import configure_logging
from app.services.document_service import (
    index_document_version,
    upload_document,
    upload_revision,
)

configure_logging("INFO")
logger = logging.getLogger(__name__)

DEFAULT_DATASET_ROOT = Path(r"D:\Agentic RAG Documents")
MANIFEST_REL_PATH = Path("_verification_reports") / "dataset_manifest_94_enriched.csv"

COMPANY_ADMIN_MAP: dict[str, tuple[str, str]] = {
    "kova": ("COMP001", "KOVA_CADMIN"),
    "navjeevan": ("COMP002", "NAV_CADMIN"),
    "asteron": ("COMP003", "AST_CADMIN"),
}

# Maps all 26 manifest (Company, Department) folders -> exact seeded DB department codes.
FOLDER_DEPT_MAP: dict[tuple[str, str], str] = {
    # Kova (COMP001)
    ("kova", "customer_support"): "CUSTOMER_SUCCESS_SUPPORT",
    ("kova", "cybersecurity"): "DEVOPS_CLOUD_INFRASTRUCTURE",
    ("kova", "finance_accounts"): "FINANCE_ACCOUNTING",
    ("kova", "human_resources"): "HUMAN_RESOURCES_PEOPLE_OPERATION",
    ("kova", "it_infrastructure"): "DEVOPS_CLOUD_INFRASTRUCTURE",
    ("kova", "legal_compliance"): "LEGAL_RISK_COMPLIANCE",
    ("kova", "project_management"): "PRODUCT_MANAGEMENT",
    ("kova", "quality_assurance"): "QUALITY_ASSURANCE_TESTING",
    ("kova", "software_development"): "ENGINEERING_SOFTWARE_DEVELOPMENT",
    # Navjeevan (COMP002)
    ("navjeevan", "biomedical_engineering"): "FACILITY_MANAGEMENT_MAINTENANCE",
    ("navjeevan", "emergency_trauma_care"): "EMERGENCY_CRITICAL_CARE",
    ("navjeevan", "facility_management"): "FACILITY_MANAGEMENT_MAINTENANCE",
    ("navjeevan", "infection_control"): "QUALITY_ASSURANCE_PATIENT_SAFETY",
    ("navjeevan", "laboratory_diagnostics"): "DIAGNOSTICS_LABORATORY_SERVICES",
    # Mapped to HOSPITAL_ADMINISTRATION so NAV_DOC accesses patient:case-881 via scoped grant.
    ("navjeevan", "medical_records"): "HOSPITAL_ADMINISTRATION",
    ("navjeevan", "nursing"): "NURSING_SERVICES",
    ("navjeevan", "pharmacy"): "PHARMACY",
    ("navjeevan", "radiology_imaging"): "DIAGNOSTICS_LABORATORY_SERVICES",
    # Asteron (COMP003)
    ("asteron", "ehs"): "HEALTH_SAFETY_ENVIRONMENT",
    ("asteron", "electrical_automation"): "ELECTRICAL_AUTOMATION_ENGINEERIN",
    ("asteron", "finance_accounts"): "FINANCE_ACCOUNTS",
    ("asteron", "maintenance_engineering"): "MAINTENANCE_UTILITIES",
    ("asteron", "mechanical_design_engineering"): "MECHANICAL_PRODUCT_ENGINEERING",
    ("asteron", "production_manufacturing"): "PRODUCTION_MANUFACTURING",
    ("asteron", "quality_assurance"): "QUALITY_CONTROL_QUALITY_ASSURANC",
    ("asteron", "warehouse_logistics"): "SUPPLY_CHAIN_LOGISTICS",
}

SCOPE_KEY_OVERRIDES: dict[str, str] = {
    "Ideambox_Geometric_Dimensioning_Tolerancing_Guidelines.pdf": "project:press-x200",
}

MIME_BY_EXTENSION: dict[str, str] = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _map_doc_type(origin_type: str, filename: str) -> str:
    """Convert manifest provenance DocumentType labels into backend doc_type categories."""
    origin = origin_type.strip().lower()
    lower = filename.lower()
    if origin == "synthetic_sop":
        return "sop"
    if origin == "synthetic_financial_document":
        return "report"
    if origin == "synthetic_patient_record":
        return "clinical_record"
    if origin in {"public_reference_image", "modified_reference_image"}:
        drawing_terms = (
            "drawing",
            "schematic",
            "topology",
            "architecture",
            "cross_section",
            "workflow",
            "lifecycle",
            "process",
            "chart",
            "labelled",
            "illustration",
        )
        return "drawing" if any(k in lower for k in drawing_terms) else "other"
    if "sop" in lower or "checklist" in lower or "procedure" in lower:
        return "sop"
    if "manual" in lower or "handbook" in lower:
        return "manual"
    policy_terms = ("rules", "act_", "directions", "guideline", "safety", "hygiene", "waste")
    if any(k in lower for k in policy_terms):
        return "policy"
    spec_terms = ("architecture", "nist_sp", "istqb", "pm2_")
    if any(k in lower for k in spec_terms):
        return "specification"
    return "other"


def _base_key(company: str, department: str, filename: str) -> tuple[str, str, str]:
    """Normalize a file path identity so rev1/unversioned and rev2 share one logical key."""
    stem = re.sub(r"_rev\d+$", "", Path(filename).stem, flags=re.IGNORECASE)
    return (company.strip().lower(), department.strip().lower(), stem.lower())


def _make_title(filename: str) -> str:
    """Convert a filename like Foo_Bar_SOP_rev1.pdf into 'Foo Bar SOP'."""
    stem = re.sub(r"_rev\d+$", "", Path(filename).stem, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", stem.replace("_", " ")).strip()


def _read_manifest(dataset_root: Path) -> list[dict[str, str]]:
    manifest_path = dataset_root / MANIFEST_REL_PATH
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest not found at {manifest_path}")
    with manifest_path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


async def _load_tenant_admin_contexts(
    owner_factory,
) -> tuple[dict[str, AuthSessionData], dict[tuple[str, str], uuid.UUID]]:
    """Fetch Content Admin session contexts and department IDs for all 3 seeded tenants."""
    sessions: dict[str, AuthSessionData] = {}
    dept_ids: dict[tuple[str, str], uuid.UUID] = {}

    async with owner_factory() as session:
        for company_key, (tenant_code, admin_code) in COMPANY_ADMIN_MAP.items():
            tenant = (
                await session.execute(select(Tenant).where(Tenant.code == tenant_code))
            ).scalar_one()
            emp, role = (
                await session.execute(
                    select(Employee, Role)
                    .join(Role, Role.id == Employee.role_id)
                    .where(
                        Employee.tenant_id == tenant.id,
                        Employee.employee_code == admin_code,
                    )
                )
            ).one()
            sessions[company_key] = AuthSessionData(
                jti=f"seed-loader-{tenant_code}",
                tenant_id=tenant.id,
                tenant_code=tenant.code,
                tenant_name=tenant.name,
                employee_id=emp.id,
                employee_code=emp.employee_code,
                full_name=emp.full_name,
                role_type="content_admin",
                role_tier="content_admin",
                role_id=role.id,
                role_code=role.code,
                role_name=role.name,
                can_upload=True,
                can_download=True,
                department_id=None,
                department_code=None,
                department_name=None,
                active_department_id=None,
                cross_department_grants=[],
                authorized_scope_keys=[],
            )
            depts = (
                await session.execute(
                    select(Department).where(Department.tenant_id == tenant.id)
                )
            ).scalars().all()
            for dept in depts:
                dept_ids[(tenant_code, dept.code)] = dept.id

    return sessions, dept_ids


async def load_seed_documents(dataset_root: Path, *, dry_run: bool = False) -> None:
    """Ingest the 82 base manifest files as approved documents and index them in pgvector."""
    all_rows = _read_manifest(dataset_root)
    base_rows = [r for r in all_rows if r["Revision"].strip().lower() != "rev2"]
    skipped_rev2 = len(all_rows) - len(base_rows)
    logger.info(
        "Loaded manifest: %d total rows (%d base files to process, %d rev2 skipped for Phase 08).",
        len(all_rows),
        len(base_rows),
        skipped_rev2,
    )

    if dry_run:
        missing_files = 0
        for idx, row in enumerate(base_rows, start=1):
            company = row["Company"].strip().lower()
            folder = row["Department"].strip().lower()
            tenant_code = COMPANY_ADMIN_MAP[company][0]
            dept_code = FOLDER_DEPT_MAP[(company, folder)]
            rel_path = Path(row["RelativePath"].strip().replace("\\", "/"))
            abs_path = dataset_root / "seed_data" / rel_path
            if not abs_path.is_file():
                missing_files += 1
                logger.error("[%d/%d] MISSING: %s", idx, len(base_rows), abs_path)
                continue
            doc_type = _map_doc_type(row["DocumentType"], row["FileName"])
            scope_key = (
                SCOPE_KEY_OVERRIDES.get(row["FileName"].strip())
                or row["AccessTag"].strip()
                or None
            )
            logger.info(
                "[%d/%d] %s | %s | %-15s | scope=%s | %s",
                idx,
                len(base_rows),
                tenant_code,
                dept_code,
                doc_type,
                scope_key or "-",
                row["FileName"],
            )
        logger.info("Dry run complete. Missing files: %d", missing_files)
        return

    settings = get_settings()
    settings.storage_root.mkdir(parents=True, exist_ok=True)
    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    counts = {"uploaded": 0, "reused": 0, "indexed": 0, "skipped_no_text": 0, "errors": 0}

    try:
        admin_sessions, dept_ids = await _load_tenant_admin_contexts(owner_factory)

        for idx, row in enumerate(base_rows, start=1):
            company = row["Company"].strip().lower()
            folder = row["Department"].strip().lower()
            filename = row["FileName"].strip()
            ext = row["Extension"].strip().lower()
            expected_sha = row["SHA256"].strip().lower()
            abs_path = dataset_root / "seed_data" / Path(row["RelativePath"].strip().replace("\\", "/"))

            if not abs_path.is_file():
                logger.error("[%d/%d] File missing on disk: %s", idx, len(base_rows), abs_path)
                counts["errors"] += 1
                continue

            admin_session = admin_sessions[company]
            dept_id = dept_ids[(admin_session.tenant_code, FOLDER_DEPT_MAP[(company, folder)])]
            doc_type = _map_doc_type(row["DocumentType"], filename)
            scope_key = SCOPE_KEY_OVERRIDES.get(filename) or row["AccessTag"].strip() or None
            change_notes = (
                f"Seed import | origin={row['DataOrigin'].strip()} "
                f"| confidentiality={row['Confidentiality'].strip()} "
                f"| source_type={row['DocumentType'].strip()} | rev={row['Revision'].strip()}"
            )
            ctx = DbSecurityContext(
                tenant_id=admin_session.tenant_id,
                employee_id=admin_session.employee_id,
                role_type="content_admin",
            )

            try:
                doc_id: uuid.UUID | None = None
                ver_id: uuid.UUID | None = None
                already_indexed = False

                async for db in get_scoped_session(app_factory, ctx):
                    existing = (
                        await db.execute(
                            select(DocumentVersion).where(
                                DocumentVersion.tenant_id == admin_session.tenant_id,
                                DocumentVersion.sha256_checksum == expected_sha,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        doc_id = existing.document_id
                        ver_id = existing.id
                        meta = (
                            await db.execute(
                                select(KnowledgeMetadata).where(
                                    KnowledgeMetadata.document_version_id == existing.id
                                )
                            )
                        ).scalar_one_or_none()
                        already_indexed = meta is not None
                        counts["reused"] += 1
                    else:
                        mime_type = MIME_BY_EXTENSION.get(ext, "application/octet-stream")
                        upload = UploadFile(
                            file=io.BytesIO(abs_path.read_bytes()),
                            filename=filename,
                            headers=Headers({"content-type": mime_type}),
                        )
                        uploaded = await upload_document(
                            db,
                            admin_session,
                            file=upload,
                            title=_make_title(filename),
                            doc_type=doc_type,
                            department_id=dept_id,
                            scope_key=scope_key,
                            change_notes=change_notes,
                        )
                        doc_id = uploaded.document.id
                        ver_id = uploaded.version.id
                        counts["uploaded"] += 1

                if already_indexed:
                    logger.info(
                        "[%d/%d] Already indexed: %s | %s",
                        idx,
                        len(base_rows),
                        admin_session.tenant_code,
                        filename,
                    )
                    continue

                assert doc_id is not None and ver_id is not None
                async for db in get_scoped_session(app_factory, ctx):
                    result = await index_document_version(
                        db,
                        admin_session,
                        document_id=doc_id,
                        version_id=ver_id,
                    )
                    if result.status == "indexed":
                        counts["indexed"] += 1
                    else:
                        counts["skipped_no_text"] += 1
                    logger.info(
                        "[%d/%d] %s | %s | %s (%d chunks)",
                        idx,
                        len(base_rows),
                        admin_session.tenant_code,
                        result.status,
                        filename,
                        result.indexed_chunks,
                    )
            except HTTPException as exc:
                counts["errors"] += 1
                logger.error(
                    "[%d/%d] Failed (%s) for %s: %s",
                    idx,
                    len(base_rows),
                    exc.status_code,
                    filename,
                    exc.detail,
                )
            except Exception:
                counts["errors"] += 1
                logger.exception("[%d/%d] Unexpected failure for %s", idx, len(base_rows), filename)
    finally:
        await app_engine.dispose()
        await owner_engine.dispose()

    logger.info(
        "Seed complete | uploaded=%d reused=%d indexed=%d skipped_no_text=%d errors=%d",
        counts["uploaded"],
        counts["reused"],
        counts["indexed"],
        counts["skipped_no_text"],
        counts["errors"],
    )


async def load_rev2_revisions(dataset_root: Path, *, dry_run: bool = False) -> None:
    """Promote the 12 manifest rev2 files onto their base documents, superseding rev1."""
    all_rows = _read_manifest(dataset_root)
    base_by_key = {
        _base_key(r["Company"], r["Department"], r["FileName"]): r
        for r in all_rows
        if r["Revision"].strip().lower() != "rev2"
    }
    rev2_rows = [r for r in all_rows if r["Revision"].strip().lower() == "rev2"]
    logger.info("Found %d rev2 revision files to match and promote.", len(rev2_rows))

    if dry_run:
        for idx, row in enumerate(rev2_rows, start=1):
            key = _base_key(row["Company"], row["Department"], row["FileName"])
            base = base_by_key.get(key)
            abs_path = dataset_root / "seed_data" / Path(row["RelativePath"].strip().replace("\\", "/"))
            status_tag = "OK" if (base and abs_path.is_file()) else "MISSING"
            logger.info(
                "[%d/%d] %s | %s -> %s",
                idx,
                len(rev2_rows),
                status_tag,
                base["FileName"] if base else "NO_BASE_MATCH",
                row["FileName"],
            )
        return

    settings = get_settings()
    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    counts = {"promoted": 0, "skipped_exists": 0, "errors": 0}

    try:
        admin_sessions, _ = await _load_tenant_admin_contexts(owner_factory)

        for idx, row in enumerate(rev2_rows, start=1):
            company = row["Company"].strip().lower()
            filename = row["FileName"].strip()
            ext = row["Extension"].strip().lower()
            rev2_sha = row["SHA256"].strip().lower()
            key = _base_key(company, row["Department"], filename)
            base_row = base_by_key.get(key)
            abs_path = dataset_root / "seed_data" / Path(row["RelativePath"].strip().replace("\\", "/"))

            if base_row is None or not abs_path.is_file():
                logger.error("[%d/%d] Missing base pair or file for %s", idx, len(rev2_rows), filename)
                counts["errors"] += 1
                continue

            base_sha = base_row["SHA256"].strip().lower()
            admin_session = admin_sessions[company]
            ctx = DbSecurityContext(
                tenant_id=admin_session.tenant_id,
                employee_id=admin_session.employee_id,
                role_type="content_admin",
            )

            try:
                async for db in get_scoped_session(app_factory, ctx):
                    already = (
                        await db.execute(
                            select(DocumentVersion.id).where(
                                DocumentVersion.tenant_id == admin_session.tenant_id,
                                DocumentVersion.sha256_checksum == rev2_sha,
                            )
                        )
                    ).scalar_one_or_none()
                    if already is not None:
                        counts["skipped_exists"] += 1
                        logger.info("[%d/%d] Already loaded: %s", idx, len(rev2_rows), filename)
                        continue

                    base_ver = (
                        await db.execute(
                            select(DocumentVersion).where(
                                DocumentVersion.tenant_id == admin_session.tenant_id,
                                DocumentVersion.sha256_checksum == base_sha,
                            )
                        )
                    ).scalar_one_or_none()
                    if base_ver is None:
                        raise RuntimeError(
                            f"Base revision ({base_row['FileName']}) not found in DB. "
                            "Run --mode base first."
                        )

                    mime_type = MIME_BY_EXTENSION.get(ext, "application/octet-stream")
                    upload = UploadFile(
                        file=io.BytesIO(abs_path.read_bytes()),
                        filename=filename,
                        headers=Headers({"content-type": mime_type}),
                    )
                    res = await upload_revision(
                        db,
                        admin_session,
                        document_id=base_ver.document_id,
                        file=upload,
                        change_notes=f"Seed rev2 import | supersedes {base_row['FileName']}",
                    )
                    counts["promoted"] += 1
                    logger.info(
                        "[%d/%d] %s | rev%d %s | %s (%s chunks)",
                        idx,
                        len(rev2_rows),
                        admin_session.tenant_code,
                        res.version.revision_number,
                        res.index_status,
                        filename,
                        res.indexed_chunks,
                    )
            except Exception:
                counts["errors"] += 1
                logger.exception("[%d/%d] Failed rev2 promotion for %s", idx, len(rev2_rows), filename)
    finally:
        await app_engine.dispose()
        await owner_engine.dispose()

    logger.info(
        "Rev2 load complete | promoted=%d skipped_exists=%d errors=%d",
        counts["promoted"],
        counts["skipped_exists"],
        counts["errors"],
    )


async def verify_duplicate_backup(dataset_root: Path) -> None:
    """Confirm every file under _duplicate_backup/ is blocked with HTTP 409 SHA-256 detection."""
    dup_root = dataset_root / "_duplicate_backup"
    if not dup_root.is_dir():
        raise FileNotFoundError(f"Duplicate backup folder not found at {dup_root}")

    files = sorted(p for p in dup_root.rglob("*") if p.is_file())
    logger.info("Testing %d backup duplicate files against SHA-256 guard.", len(files))

    settings = get_settings()
    owner_engine, owner_factory = create_engine_and_sessionmaker(settings.database_migration_url)
    app_engine, app_factory = create_engine_and_sessionmaker(settings.database_url)
    counts = {"blocked_409": 0, "unexpected_pass": 0, "skipped": 0}

    try:
        admin_sessions, dept_ids = await _load_tenant_admin_contexts(owner_factory)
        fallback_dept_by_tenant = {
            t_code: d_id for (t_code, _), d_id in dept_ids.items()
        }

        for idx, file_path in enumerate(files, start=1):
            company = file_path.relative_to(dup_root).parts[0].lower()
            if company not in admin_sessions:
                prefix = file_path.name.split("_", 1)[0].lower()
                company = prefix if prefix in admin_sessions else company
            mime_type = MIME_BY_EXTENSION.get(file_path.suffix.lower())
            if company not in admin_sessions or mime_type is None:
                counts["skipped"] += 1
                logger.warning("[%d/%d] Skipped unrecognized file: %s", idx, len(files), file_path)
                continue

            admin_session = admin_sessions[company]
            ctx = DbSecurityContext(
                tenant_id=admin_session.tenant_id,
                employee_id=admin_session.employee_id,
                role_type="content_admin",
            )
            upload = UploadFile(
                file=io.BytesIO(file_path.read_bytes()),
                filename=file_path.name,
                headers=Headers({"content-type": mime_type}),
            )

            try:
                async for db in get_scoped_session(app_factory, ctx):
                    await upload_document(
                        db,
                        admin_session,
                        file=upload,
                        title=_make_title(file_path.name),
                        doc_type="other",
                        department_id=fallback_dept_by_tenant[admin_session.tenant_code],
                    )
                    # Roll back cleanly if a non-duplicate file ever slips into _duplicate_backup/.
                    raise RuntimeError("UNEXPECTED_NON_DUPLICATE")
            except HTTPException as exc:
                if exc.status_code == 409:
                    counts["blocked_409"] += 1
                    logger.info(
                        "[%d/%d] BLOCKED (409) | %s | %s",
                        idx,
                        len(files),
                        admin_session.tenant_code,
                        file_path.name,
                    )
                else:
                    counts["unexpected_pass"] += 1
                    logger.error(
                        "[%d/%d] Unexpected HTTP %s for %s: %s",
                        idx,
                        len(files),
                        exc.status_code,
                        file_path.name,
                        exc.detail,
                    )
            except RuntimeError as exc:
                if str(exc) == "UNEXPECTED_NON_DUPLICATE":
                    counts["unexpected_pass"] += 1
                    logger.error(
                        "[%d/%d] NOT A DUPLICATE (rolled back): %s",
                        idx,
                        len(files),
                        file_path.name,
                    )
                else:
                    raise
    finally:
        await app_engine.dispose()
        await owner_engine.dispose()

    logger.info(
        "Duplicate check complete | blocked_409=%d unexpected=%d skipped=%d",
        counts["blocked_409"],
        counts["unexpected_pass"],
        counts["skipped"],
    )


def main() -> None:
    """CLI entry point for base seeding, rev2 promotion, and duplicate verification."""
    parser = argparse.ArgumentParser(description="Load seed documents, rev2 updates, or check dups.")
    parser.add_argument(
        "--dataset-root",
        type=Path,
        default=DEFAULT_DATASET_ROOT,
        help="Root directory containing seed_data/, _duplicate_backup/, and _verification_reports/.",
    )
    parser.add_argument(
        "--mode",
        choices=("base", "rev2", "duplicates"),
        default="base",
        help="Operation mode: base (82 files), rev2 (12 updates), or duplicates (409 test).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate manifest paths and mappings without writing files or DB rows.",
    )
    args = parser.parse_args()

    if args.mode == "base":
        asyncio.run(load_seed_documents(args.dataset_root, dry_run=args.dry_run))
    elif args.mode == "rev2":
        asyncio.run(load_rev2_revisions(args.dataset_root, dry_run=args.dry_run))
    else:
        asyncio.run(verify_duplicate_backup(args.dataset_root))


if __name__ == "__main__":
    main()