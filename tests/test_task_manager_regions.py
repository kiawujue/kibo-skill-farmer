import unittest

import task_manager
import pet_initializer


class TaskManagerRegionTests(unittest.TestCase):
    def test_preview_fills_missing_legacy_slots_but_respects_saved_deletions(self):
        record = {'id': 'first', 'name': '焰翎龙', 'page': 3, 'row': 6,
                  'column': 4, 'viewport': 'bottom', 'scan_order': 0}
        preview = task_manager._preview_records({'records': [record]})
        positions = task_manager._position_map(preview)
        self.assertEqual(len(positions), 30)
        self.assertEqual(positions[(3, 6, 4)], record)
        self.assertEqual(positions[(3, 6, 5)]['name'], '')
        self.assertEqual(positions[(3, 1, 1)]['name'], '')
        self.assertEqual(task_manager._preview_records({
            'records': [record], 'scan_includes_empty_slots': True,
        }), [record])

    def test_import_keeps_first_normalized_name_and_all_blank_slots(self):
        records = [{'id': str(index), 'name': name} for index, name in enumerate(
            ('焰翎龙', '', '异色焰翎龙', '理羽兽', ''))]
        imported = task_manager._first_named_records(records)
        self.assertEqual([(record['id'], record['name']) for record in imported],
                         [('0', '焰翎龙'), ('1', ''), ('3', '理羽兽'), ('4', '')])

    def test_closer_pairs_rank_ahead_of_two_character_differences(self):
        records = [{'name': name} for name in ('小白白', '小黑黑', '蓝角刺', '蓝角兽', '')]
        self.assertEqual(pet_initializer.find_similar_names(records),
                         ['蓝角刺', '蓝角兽', '小白白', '小黑黑'])

    def test_similar_name_filter_hides_existing_names_by_normalized_name(self):
        names = ['已有 宠物', '新宠物']
        self.assertEqual(task_manager._visible_similar_names(names, {'已有宠物': 12}, True), ['新宠物'])
        self.assertEqual(task_manager._visible_similar_names(names, {'已有宠物': 12}, False), names)

    def test_rect_dict_accepts_saved_width_height_mapping(self):
        self.assertEqual(
            task_manager._rect_dict({'left': '525', 'top': '193', 'width': '55', 'height': '49'}),
            {'left': 525, 'top': 193, 'width': 55, 'height': 49},
        )

    def test_rect_dict_accepts_edge_mapping_and_tuple(self):
        expected = {'left': 525, 'top': 193, 'width': 55, 'height': 49}
        self.assertEqual(task_manager._rect_dict({'left': 525, 'top': 193, 'right': 580, 'bottom': 242}), expected)
        self.assertEqual(task_manager._rect_dict((525, 193, 580, 242)), expected)

    def test_rect_dict_rejects_non_numeric_or_empty_coordinates(self):
        for rect in (
            {'left': 'left', 'top': 193, 'width': 55, 'height': 49},
            {'left': 525, 'top': 193, 'width': 0, 'height': 49},
        ):
            with self.subTest(rect=rect), self.assertRaises((TypeError, ValueError)):
                task_manager._rect_dict(rect)


if __name__ == '__main__':
    unittest.main()