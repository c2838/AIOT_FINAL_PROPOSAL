-- 以原始量測時間查小視窗。INTEGER PRIMARY KEY 同時提供排序與範圍索引。
CREATE TABLE demo_readings (
    measured_ms INTEGER PRIMARY KEY,
    received_ms INTEGER NOT NULL,
    temperature_c REAL,
    relative_humidity_pct REAL,
    quality_flag TEXT NOT NULL
);

-- 一個瀏覽器對同一事件只有一筆詢問。瀏覽器憑證與對外回覆 ID 各自獨立。
CREATE TABLE demo_inquiries (
    owner TEXT NOT NULL,
    event_id TEXT NOT NULL,
    feedback_id TEXT NOT NULL UNIQUE,
    asked_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (owner, event_id)
);

-- 每次更正只追加版本。查詢時先從詢問表確認擁有者。
CREATE TABLE demo_feedback_versions (
    feedback_id TEXT NOT NULL REFERENCES demo_inquiries(feedback_id),
    feedback_version INTEGER NOT NULL CHECK (feedback_version > 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'expired', 'confirmed', 'uncertain')),
    replied_at TEXT,
    operation_at TEXT,
    operation_label TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (feedback_id, feedback_version)
);
