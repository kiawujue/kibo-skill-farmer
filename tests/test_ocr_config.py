import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ocr_config


class OcrConfigTests(unittest.TestCase):
    def test_default_yaml_preserves_configured_models(self):
        config = ocr_config.load_cnocr_config()

        self.assertEqual(config['rec_model_name'], 'multi_PP-OCRv6_small')
        self.assertEqual(config['det_model_name'], 'naive_det')
        self.assertEqual(config['rec_model_backend'], 'onnx')
        self.assertEqual(config['context'], 'gpu')
        self.assertEqual(config['det_model_backend'], 'onnx')

    def test_custom_options_and_relative_model_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / 'config.yaml'
            config_path.write_text(
                'cnocr:\n'
                '  rec_model_name: custom_rec\n'
                '  det_model_name: naive_det\n'
                '  context: cuda:0\n'
                '  cand_alphabet: "0123456789"\n'
                '  rec_model_fp: models/recognizer.onnx\n'
                '  det_more_configs:\n'
                '    box_score_thresh: 0.4\n',
                encoding='utf-8',
            )

            config = ocr_config.load_cnocr_config(config_path)

        self.assertEqual(config['rec_model_name'], 'custom_rec')
        self.assertEqual(config['det_model_name'], 'naive_det')
        self.assertEqual(config['context'], 'cuda:0')
        self.assertEqual(config['cand_alphabet'], '0123456789')
        self.assertEqual(config['rec_model_fp'], str(root / 'models' / 'recognizer.onnx'))
        self.assertEqual(config['det_more_configs'], {'box_score_thresh': 0.4})
        self.assertEqual(config['rec_model_backend'], 'onnx')

    def test_rejects_unknown_options_and_invalid_yaml(self):
        cases = (
            ('cnocr:\n  typo_model_name: custom\n', '不支持的 CnOCR 参数'),
            ('cnocr: [', '无法解析 OCR 配置文件'),
            ('cnocr: not-a-map\n', 'cnocr 必须是 YAML 映射'),
        )
        for content, expected_message in cases:
            with self.subTest(content=content), tempfile.TemporaryDirectory() as directory:
                config_path = Path(directory) / 'config.yaml'
                config_path.write_text(content, encoding='utf-8')
                with self.assertRaisesRegex(ValueError, expected_message):
                    ocr_config.load_cnocr_config(config_path)

    def test_engine_factory_forwards_yaml_options_to_cnocr(self):
        engine = object()
        constructor = Mock(return_value=engine)
        fake_cnocr = types.ModuleType('cnocr')
        fake_cnocr.CnOcr = constructor
        expected_options = {
            'rec_model_name': 'custom_rec',
            'det_model_name': 'naive_det',
            'rec_model_backend': 'onnx',
        }

        with patch.dict(sys.modules, {'cnocr': fake_cnocr}), patch.object(
            ocr_config, 'load_cnocr_config', return_value=expected_options,
        ):
            result = ocr_config.create_cnocr_engine()

        self.assertIs(result, engine)
        constructor.assert_called_once_with(**expected_options)


if __name__ == '__main__':
    unittest.main()