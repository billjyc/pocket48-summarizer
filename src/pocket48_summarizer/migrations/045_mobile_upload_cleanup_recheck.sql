BEGIN IMMEDIATE;

-- 持久化清理阶段：0=首次删除（成功后再安排迟到 PUT 复查），1=已进入复查。
ALTER TABLE mobile_uploads ADD COLUMN cleanup_recheck INTEGER NOT NULL DEFAULT 0
    CHECK(cleanup_recheck IN (0, 1));

-- 旧数据库中仍带 cleanup_after_ms 的 deleted 记录说明清理/复查尚未收尾：
-- 交由复查阶段接管，成功删除一次后即停止调度，避免继续无限 DELETE。
UPDATE mobile_uploads SET cleanup_recheck = 1
WHERE state = 'deleted' AND cleanup_after_ms IS NOT NULL;

COMMIT;
