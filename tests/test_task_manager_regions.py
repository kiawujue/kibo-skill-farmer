import unittest

import task_manager


class TaskManagerRegionTests(unittest.TestCase):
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