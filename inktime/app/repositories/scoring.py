from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import uuid4

from inktime.app.db import Database
from inktime.app.domain.analysis.scoring import DEFAULT_RANKING_WEIGHTS, normalize_scoring_rules
from inktime.app.repositories.settings import SettingsRepository


# Legacy beauty/technical values in new rows only satisfy the original SQL
# constraint. Contract 4 consumers use visual_weight/local_weight exclusively.
SETTING_KEYS = {"rules": "analysis.scoring_rules"}

class ScoringProfileRepository:
    def __init__(self, database: Database, settings: SettingsRepository) -> None:
        self.database = database
        self.settings = settings

    def _settings_snapshot(self) -> dict:
        return {
            "rules": normalize_scoring_rules(self.settings.get(SETTING_KEYS["rules"], "")),
            "memory_weight": 67.0, "visual_weight": 33.0, "local_weight": 0.0,
        }

    def ensure_initial(self) -> str:
        snapshot = self._settings_snapshot()
        version_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        with self.database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                active = connection.execute(
                    "SELECT id FROM scoring_rule_versions WHERE is_active=1"
                ).fetchone()
                if active:
                    connection.execute("COMMIT")
                    return str(active["id"])
                connection.execute(
                    """
                    INSERT INTO scoring_rule_versions(
                        id,name,rules,memory_weight,visual_weight,local_weight,
                        beauty_weight,technical_weight,emotion_weight,ranking_contract_version,
                        legacy_favorite_score_bonus,is_active,created_by,created_at
                    ) VALUES (?,?,?,?,?,?,33,0,0,4,0,1,NULL,?)
                    """,
                    (
                        version_id,
                        "預設評分規則",
                        snapshot["rules"],
                        snapshot["memory_weight"],
                        snapshot["visual_weight"],
                        snapshot["local_weight"],
                        now,
                    ),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return version_id

    def current(self) -> dict:
        with self.database.session() as connection:
            row = connection.execute("SELECT * FROM scoring_rule_versions WHERE is_active=1").fetchone()
        if row is None:
            self.ensure_initial()
            return self.current()
        return dict(row)

    def count(self) -> int:
        with self.database.session() as connection:
            return connection.execute("SELECT COUNT(*) FROM scoring_rule_versions").fetchone()[0]

    def list(self, limit: int = 50, *, offset: int = 0) -> list[dict]:
        with self.database.session() as connection:
            rows = connection.execute(
                "SELECT * FROM scoring_rule_versions ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?",
                (max(1, min(limit, 200)), max(0, offset)),
            ).fetchall()
        return [dict(row) for row in rows]

    def create(
        self,
        *,
        name: str,
        rules: str,
        created_by: str,
        source_ip: str,
        restored_from_version_id: str | None = None,
    ) -> dict:
        clean_name = name.strip()
        clean_rules = normalize_scoring_rules(rules)
        if not clean_name or len(clean_name) > 80:
            raise ValueError("版本名稱必須為 1 到 80 個字元")
        values = dict(DEFAULT_RANKING_WEIGHTS)

        version_id = str(uuid4())
        now = datetime.now(timezone.utc).isoformat()
        setting_values = {SETTING_KEYS["rules"]: clean_rules}
        with self.database.session() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                before = self.settings._values_from_connection(connection)
                after = before | setting_values
                self.settings._validate_all(after)
                changed_settings = {
                    key: value for key, value in setting_values.items() if before.get(key) != value
                }
                if changed_settings:
                    self.settings._create_snapshot(
                        connection,
                        before=before,
                        after=after,
                        changed=changed_settings,
                        actor_id=created_by,
                        source_ip=source_ip,
                        reason=f"評分控制中心：{clean_name}",
                        rollback_source_snapshot_id=None,
                    )
                for key, value in changed_settings.items():
                    previous = connection.execute(
                        "SELECT value_json FROM settings WHERE key=?", (key,)
                    ).fetchone()
                    if previous is None:
                        raise KeyError(key)
                    encoded = json.dumps(value, ensure_ascii=False)
                    connection.execute(
                        "UPDATE settings SET value_json=?,updated_by=?,updated_at=? WHERE key=?",
                        (encoded, created_by, now, key),
                    )
                    connection.execute(
                        """
                        INSERT INTO setting_history(
                            key,changed_at,changed_by,old_value_summary,new_value_summary,source_ip,
                            requires_restart
                        ) VALUES (?,?,?,?,?,?,0)
                        """,
                        (
                            key,
                            now,
                            created_by,
                            str(previous["value_json"])[:500],
                            encoded[:500],
                            source_ip[:64],
                        ),
                    )
                connection.execute("UPDATE scoring_rule_versions SET is_active=0 WHERE is_active=1")
                connection.execute(
                    """
                    INSERT INTO scoring_rule_versions(
                        id,name,rules,memory_weight,visual_weight,local_weight,
                        beauty_weight,technical_weight,emotion_weight,ranking_contract_version,
                        legacy_favorite_score_bonus,is_active,created_by,created_at
                    ) VALUES (?,?,?,?,?,?,33,0,0,4,0,1,?,?)
                    """,
                    (
                        version_id,
                        clean_name,
                        clean_rules,
                        values["memory"],
                        values["visual"],
                        values["local_quality"],
                        created_by,
                        now,
                    ),
                )
                if restored_from_version_id is not None:
                    connection.execute(
                        "INSERT INTO activity_events(source,source_id,severity,component,event,message,details_json,created_at) "
                        "VALUES ('scoring',?,'INFO','scoring','scoring_restored',?,?,?)",
                        (version_id, f"已還原評分版本：{clean_name}",
                         json.dumps({"restored_from_version_id": restored_from_version_id, "version_id": version_id}, ensure_ascii=False), now),
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        self.settings.invalidate_runtime_cache()
        return self.get(version_id)

    def get(self, version_id: str) -> dict:
        with self.database.session() as connection:
            row = connection.execute(
                "SELECT * FROM scoring_rule_versions WHERE id=?", (version_id,)
            ).fetchone()
        if row is None:
            raise KeyError(version_id)
        return dict(row)

    def restore(self, version_id: str, *, created_by: str, source_ip: str) -> dict:
        version = self.get(version_id)
        if version["ranking_contract_version"] != 4:
            raise ValueError("舊版評分契約僅供歷史查閱，請以 Vision v4 規則建立新版本")
        return self.create(
            name=f"還原：{version['name'][:77]}",
            rules=str(version["rules"]),
            created_by=created_by,
            source_ip=source_ip,
            restored_from_version_id=version_id,
        )
