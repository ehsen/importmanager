import unittest

from importmanager.importmanager.doctype.goods_declaration.goods_declaration import share_by_value


class TestShareByValue(unittest.TestCase):
	def test_shares_add_back_exactly(self):
		for total, values in ((100001, [1, 1, 1]), (7, [10300000, 7700000, 3750000]), (465000, [10300000, 7700000, 3750000]), (99.5, [3, 7])):
			self.assertAlmostEqual(sum(share_by_value(total, values)), total, places=2)

	def test_follows_value(self):
		self.assertEqual(share_by_value(300, [100, 200]), [100, 200])

	def test_no_value_gives_nothing(self):
		self.assertEqual(share_by_value(100, [0, 0]), [0.0, 0.0])
