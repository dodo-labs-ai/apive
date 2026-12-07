from __future__ import annotations



from apive.storage.database import MIGRATIONS





def test_migration_versions_are_unique_and_strictly_increasing() -> None:
    versions = [version for version, _description, _statements in MIGRATIONS]

    assert versions == sorted(set(versions))












