"""端到端接口测试：无效页清理、空页不足残留、阈值沿用与空块保护。"""

import unittest

from app import app, engine


class CleanupFlowTest(unittest.TestCase):
    def setUp(self):
        engine.reset()
        self.client = app.test_client()

    # ---------------------------------------------------------------- helpers
    def state(self):
        return self.client.get("/api/state").get_json()

    def block(self, state, bid):
        return next(b for b in state["blocks"] if b["id"] == bid)

    def cleanup(self, threshold=20):
        res = self.client.post("/api/cleanup", json={"threshold": threshold})
        return res.status_code, res.get_json()

    def migrate(self, threshold=20):
        res = self.client.post("/api/migrate", json={"threshold": threshold})
        return res.status_code, res.get_json()

    def read(self, lpn):
        return self.client.get(f"/api/read?lpn={lpn}").get_json()

    def write(self, lpn, content, cold=False):
        return self.client.post(
            "/api/write", json={"lpn": lpn, "content": content, "cold": cold}
        ).get_json()

    # ---------------------------------------------------------------- 场景
    def test_cleanup_moves_valid_pages_across_blocks_and_erases(self):
        # 制造跨块无效副本：普通池 B07、冷数据池 B00 各留下旧版本页
        self.write(101, "覆盖v2")
        self.write(102, "覆盖v2")
        self.write(1, "冷数据覆盖v2", cold=True)
        mid = self.state()
        self.assertEqual(self.block(mid, "B07")["obsolete"], 2)
        self.assertEqual(self.block(mid, "B00")["obsolete"], 1)

        code, result = self.cleanup(20)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["moved_pages"], 7)  # B07 两页 + B00 五页
        self.assertEqual(result["residual_blocks"], [])
        erased = {e["id"]: e for e in result["erased_blocks"]}
        self.assertEqual(set(erased), {"B07", "B00"})
        self.assertEqual((erased["B07"]["erase_before"], erased["B07"]["erase_after"]), (37, 38))
        self.assertEqual((erased["B00"]["erase_before"], erased["B00"]["erase_after"]), (8, 9))
        self.assertTrue(result["threshold_updated"])

        after = self.state()
        # 被擦块全空、擦除次数 +1、池归属不变
        self.assertTrue(self.block(after, "B07")["empty"])
        self.assertTrue(self.block(after, "B00")["empty"])
        self.assertEqual(self.block(after, "B00")["pool"], "cold")
        # 全系统不再有任何无效页
        self.assertTrue(all(b["obsolete"] == 0 for b in after["blocks"]))
        # 有效页跨块搬移：内容、冷热类型照旧
        self.assertEqual(self.read(103)["block"], "B08")
        self.assertEqual(self.read(103)["content"], "普通数据 L103 · 在线业务")
        self.assertFalse(self.read(103)["cold"])
        self.assertEqual(self.read(104)["block"], "B08")
        self.assertEqual(self.read(2)["block"], "B03")
        self.assertEqual(self.read(2)["content"], "冷数据 L2 · 只读归档")
        self.assertTrue(self.read(2)["cold"])
        self.assertEqual(self.read(6)["block"], "B03")
        # 未搬动的页位置不变
        self.assertEqual(self.read(1)["block"], "B03")
        self.assertEqual(self.read(1)["content"], "冷数据覆盖v2")
        self.assertEqual(self.read(101)["block"], "B08")
        # 统计与阈值
        stats = after["stats"]
        self.assertEqual(stats["last_cleanup_moved"], 7)
        self.assertEqual(stats["total_cleanup_moved"], 7)
        self.assertEqual(stats["total_cleanup_erased"], 2)
        self.assertEqual(after["threshold"], 20)

    def test_cleanup_threshold_updates_only_when_erasing(self):
        # 没有无效页：无需清理，阈值不变
        code, result = self.cleanup(99)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "none")
        self.assertFalse(result["threshold_updated"])
        self.assertEqual(self.state()["threshold"], 20)

        # 本次擦过块：阈值更新为清理时填写的值
        self.write(201, "覆盖v2")
        code, result = self.cleanup(45)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["moved_pages"], 4)
        self.assertTrue(result["threshold_updated"])
        after = self.state()
        self.assertEqual(after["threshold"], 45)
        self.assertEqual(self.block(after, "B09")["erase"], 52)
        self.assertTrue(self.block(after, "B09")["empty"])
        self.assertEqual(self.read(202)["block"], "B08")
        self.assertEqual(self.read(202)["content"], "普通数据 L202 · 在线业务")

        # 再次清理无无效页：阈值保持 45
        code, result = self.cleanup(60)
        self.assertEqual(result["status"], "none")
        self.assertEqual(self.state()["threshold"], 45)

    def test_cleanup_rejects_bad_threshold(self):
        res = self.client.post("/api/cleanup", json={"threshold": "abc"})
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/cleanup", json={"threshold": 300})
        self.assertEqual(res.status_code, 400)

    def test_cleanup_insufficient_free_pages_leaves_residual(self):
        # 先把 B07 弄脏，再填满普通池其余空页（最后一块空块 B06 被保留）
        for lpn in (101, 102, 103):
            self.write(lpn, "覆盖v2")
        for lpn in range(500, 528):
            result = self.write(lpn, f"fill-{lpn}")
            self.assertTrue(result["ok"], f"fill {lpn} 应成功：{result}")
        state = self.state()
        self.assertEqual(state["reserved_block"], "B06")
        b07 = self.block(state, "B07")
        self.assertEqual((b07["valid"], b07["obsolete"]), (5, 3))

        # 同池可用空页为 0（保留块不计），B07 搬不走 → 残留，原状保持
        code, result = self.cleanup(20)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["moved_pages"], 0)
        self.assertEqual(result["erased_blocks"], [])
        self.assertEqual(result["residual_blocks"], ["B07"])
        self.assertFalse(result["threshold_updated"])
        after = self.state()
        b07 = self.block(after, "B07")
        self.assertEqual((b07["valid"], b07["obsolete"]), (5, 3))
        self.assertEqual(b07["erase"], 37)
        self.assertEqual(self.read(104)["block"], "B07")
        self.assertEqual(after["threshold"], 20)

        # 冷数据搬移成功消耗保留块、解除保护，普通池多出空块 B00
        code, migration = self.migrate(20)
        self.assertEqual(code, 200)
        self.assertEqual(migration["target"], "B06")
        self.assertIsNone(self.state()["reserved_block"])

        # 再次清理：B07 的有效页搬进刚擦空的 B00，块被擦净
        code, result = self.cleanup(20)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["moved_pages"], 5)
        self.assertEqual(result["residual_blocks"], [])
        after = self.state()
        self.assertTrue(self.block(after, "B07")["empty"])
        self.assertEqual(self.block(after, "B07")["erase"], 38)
        page = self.read(104)
        self.assertEqual(page["block"], "B00")
        self.assertEqual(page["content"], "普通数据 L104 · 在线业务")

    def test_reserved_block_flow_write_refusal_then_migration(self):
        # 清理把阈值抬到 50：只剩 B06 符合搬移条件 → 保留给搬移
        self.write(101, "覆盖v2")
        self.write(102, "覆盖v2")
        code, result = self.cleanup(50)
        self.assertEqual(code, 200)
        self.assertEqual(result["status"], "success")
        state = self.state()
        self.assertEqual(state["threshold"], 50)
        self.assertEqual(state["reserved_block"], "B06")

        # 其他位置照常分配：普通写入落到非保留块
        written = self.write(600, "普通业务数据")
        self.assertTrue(written["ok"])
        self.assertEqual(written["block"], "B08")
        for lpn in range(601, 631):
            result = self.write(lpn, f"fill-{lpn}")
            self.assertTrue(result["ok"], f"fill {lpn} 应成功：{result}")
            self.assertNotEqual(result["block"], "B06")
        state = self.state()
        self.assertEqual(state["reserved_block"], "B06")
        self.assertTrue(self.block(state, "B06")["empty"])

        # 只能占用保留块时：拒绝写入并提示先搬移，数据/映射/擦除次数照旧
        erase_before = {b["id"]: b["erase"] for b in state["blocks"]}
        before = self.read(103)
        blocked = self.write(103, "不应落盘")
        self.assertFalse(blocked["ok"])
        self.assertIn("搬移", blocked["error"])
        self.assertIn("B06", blocked["error"])
        after = self.read(103)
        self.assertEqual((before["block"], before["page"]), (after["block"], after["page"]))
        self.assertEqual(after["content"], before["content"])
        state = self.state()
        self.assertEqual({b["id"]: b["erase"] for b in state["blocks"]}, erase_before)
        b08 = self.block(state, "B08")
        self.assertEqual(b08["obsolete"], 0)  # 未产生新的无效页
        self.assertEqual(self.block(state, "B06")["erase"], 62)

        # 按同一阈值搬移：保留块正是目标块，成功后保护解除
        code, migration = self.migrate(50)
        self.assertEqual(code, 200)
        self.assertEqual(migration["status"], "success")
        self.assertEqual(migration["source"], "B00")
        self.assertEqual(migration["target"], "B06")
        self.assertEqual(migration["pages_moved"], 6)
        self.assertIsNone(self.state()["reserved_block"])

        # 保护解除后普通写入立即可用（落进刚擦空的 B00）
        written = self.write(700, "搬移后的普通数据")
        self.assertTrue(written["ok"])
        self.assertEqual(written["block"], "B00")


if __name__ == "__main__":
    unittest.main()
