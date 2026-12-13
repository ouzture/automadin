from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from automadin.models.flow import AutomationFlow, FlowCommand
from automadin.models.visual_target_profile import VisualTargetExample, VisualTargetProfile
from automadin.services.database import DatabaseMigrationError, DatabaseService
from automadin.services.database_transfer import (
    apply_pending_database_import,
    stage_database_import,
)


def _example(*, provenance: str = "manual") -> VisualTargetExample:
    return VisualTargetExample(
        example_id=str(uuid4()), png_bytes=b"synthetic-png", mask_png_bytes=b"synthetic-mask",
        source_width=100, source_height=80, target_box=(0.1, 0.2, 0.5, 0.7),
        observed_at_offset_ms=25, provenance=provenance,
    )


def _profile(name: str = "Synthetic/Target") -> VisualTargetProfile:
    return VisualTargetProfile(
        profile_id=str(uuid4()), name=name, variation_policy={"rotation": "some"},
        positive_examples=[_example()], negative_examples=[_example(provenance="tracked")],
    )


def test_profile_round_trip_replaces_owned_examples_atomically(tmp_path: Path) -> None:
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        profile = _profile()
        database.save_visual_target_profile(profile)
        loaded = database.load_visual_target_profile(profile.name)
        assert loaded is not None
        assert loaded.profile_id == profile.profile_id
        assert database.load_visual_target_profile_by_id(profile.profile_id) == loaded
        assert database.list_visual_target_profile_options() == [
            (profile.profile_id, profile.name)
        ]
        assert loaded.variation_policy["rotation"] == "some"
        assert [item.png_bytes for item in loaded.positive_examples] == [b"synthetic-png"]
        assert [item.provenance for item in loaded.negative_examples] == ["tracked"]

        first = _example(provenance="promoted_test")
        second = _example(provenance="synthetic_rotation")
        profile.positive_examples = [first, second]
        profile.negative_examples = []
        database.save_visual_target_profile(profile)
        replaced = database.load_visual_target_profile(profile.name)
        assert replaced is not None
        assert len(replaced.positive_examples) == 2
        assert replaced.positive_examples[0].provenance == "promoted_test"
        assert replaced.positive_examples[1].provenance == "synthetic_rotation"
        assert replaced.negative_examples == []
        assert database._conn.execute("SELECT COUNT(*) FROM visual_target_examples").fetchone()[0] == 2
    finally:
        database.close()


def test_profile_delete_cascades_owned_examples(tmp_path: Path) -> None:
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        profile = _profile()
        database.save_visual_target_profile(profile)
        assert database.delete_visual_target_profile(profile.name)
        assert database.load_visual_target_profile(profile.name) is None
        assert database._conn.execute("SELECT COUNT(*) FROM visual_target_examples").fetchone()[0] == 0
    finally:
        database.close()


def test_profile_name_collision_is_reported_before_sqlite_constraint(tmp_path: Path) -> None:
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        database.save_visual_target_profile(_profile("Targets/Snowflake"))
        with pytest.raises(ValueError, match="already exists"):
            database.save_visual_target_profile(_profile("targets/snowflake"))
    finally:
        database.close()


def test_folder_move_updates_profile_and_flow_reference(tmp_path: Path) -> None:
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        profile = _profile("Games/Snow/Snowflake")
        database.save_visual_target_profile(profile)
        database.save_flow(
            "Synthetic Flow",
            AutomationFlow(
                "Synthetic Flow",
                [
                    FlowCommand(
                        "click_visual_target",
                        params={"target_profile": profile.profile_id},
                    )
                ],
            ),
        )
        changes = database.move_resource_folder("Games/Snow", "Games/Winter")
        assert changes["visual_target_profile"] == [
            ("Games/Snow/Snowflake", "Games/Winter/Snowflake")
        ]
        assert database.load_visual_target_profile("Games/Winter/Snowflake") is not None
        assert (
            database.load_flow("Synthetic Flow").commands[0].params["target_profile"]
            == profile.profile_id
        )
    finally:
        database.close()


def test_profile_survives_database_export_import_and_backup(tmp_path: Path) -> None:
    source_path = tmp_path / "source.db"
    export_path = tmp_path / "export.db"
    active_path = tmp_path / "active.db"
    source = DatabaseService(str(source_path))
    active = DatabaseService(str(active_path))
    try:
        exported_profile = _profile("Synthetic/Exported")
        source.save_visual_target_profile(exported_profile)
        source.export_database(str(export_path))

        active.save_visual_target_profile(_profile("Synthetic/Existing"))
    finally:
        source.close()
        active.close()

    stage_database_import(export_path, active_path)
    result = apply_pending_database_import(active_path)
    assert result is not None and result.applied
    assert result.backup_path is not None

    restored = DatabaseService(str(active_path))
    backup = DatabaseService(str(result.backup_path))
    try:
        loaded = restored.load_visual_target_profile("Synthetic/Exported")
        assert loaded is not None
        assert loaded.positive_examples[0].png_bytes == b"synthetic-png"
        assert backup.load_visual_target_profile("Synthetic/Existing") is not None
    finally:
        restored.close()
        backup.close()


def test_profile_rename_preserves_durable_command_reference(tmp_path: Path) -> None:
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        profile = _profile("Before")
        database.save_visual_target_profile(profile)
        database.save_flow(
            "Synthetic Flow",
            AutomationFlow(
                "Synthetic Flow",
                [
                    FlowCommand(
                        "unknown",
                        params={"target_profile": profile.profile_id},
                    )
                ],
            ),
        )
        assert database.rename_visual_target_profile("Before", "After")
        assert database.load_visual_target_profile("After") is not None
        assert (
            database.load_flow("Synthetic Flow").commands[0].params["target_profile"]
            == profile.profile_id
        )
        assert database.visual_target_profile_references(profile.profile_id) == [
            "Synthetic Flow"
        ]
    finally:
        database.close()


def test_invalid_example_is_rejected_before_database_write(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="positive area"):
        VisualTargetExample(
            example_id=str(uuid4()), png_bytes=b"synthetic", mask_png_bytes=b"mask",
            source_width=10, source_height=10, target_box=(0.5, 0.1, 0.5, 0.9),
        )
    database = DatabaseService(str(tmp_path / "workspace.db"))
    try:
        assert database.list_visual_target_profiles() == []
    finally:
        database.close()


def test_profile_policy_fields_are_bounded_and_include_safe_click_point() -> None:
    profile = _profile()
    assert profile.click_policy["safe_point"] == (0.5, 0.5)
    regional_profile = VisualTargetProfile(
        profile_id=str(uuid4()),
        name="Synthetic/Regional",
        search_policy={"mode": "fixed_region", "region": (0.1, 0.2, 0.9, 0.8)},
    )
    assert regional_profile.search_policy["region"] == (0.1, 0.2, 0.9, 0.8)

    with pytest.raises(ValueError, match="unsupported fields"):
        VisualTargetProfile(
            profile_id=str(uuid4()),
            name="Synthetic/Invalid",
            variation_policy={"confidence_threshold": "0.9"},
        )


def test_profile_example_counts_are_bounded() -> None:
    with pytest.raises(ValueError, match="at most 48 target examples"):
        VisualTargetProfile(
            profile_id=str(uuid4()),
            name="Synthetic/Too many targets",
            positive_examples=[_example() for _index in range(49)],
        )
    with pytest.raises(ValueError, match="at most 16 look-alike examples"):
        VisualTargetProfile(
            profile_id=str(uuid4()),
            name="Synthetic/Too many look-alikes",
            negative_examples=[_example() for _index in range(17)],
        )


def test_v8_to_v9_migration_rolls_back_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "legacy-v8.db"
    database = DatabaseService(str(path))
    database.close()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE visual_target_examples")
        connection.execute("DROP TABLE visual_target_profiles")
        connection.execute("PRAGMA user_version = 8")
        connection.commit()

    original = DatabaseService._migrate_v8_to_v9

    def fail_after_create(service: DatabaseService) -> None:
        original(service)
        raise sqlite3.OperationalError("synthetic migration failure")

    monkeypatch.setattr(DatabaseService, "_migrate_v8_to_v9", fail_after_create)
    with pytest.raises(DatabaseMigrationError, match="synthetic migration failure"):
        DatabaseService(str(path))
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 8
        assert connection.execute("SELECT name FROM sqlite_master WHERE name = 'visual_target_profiles'").fetchone() is None
