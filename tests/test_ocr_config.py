import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ocr_config


class OcrConfigTests(unittest.TestCase):
    def test_available_free_recognition_models_are_filtered_by_installed_backend(self):
        models = {
            ('densenet_lite_136-gru', 'onnx'),
            ('number-densenet_lite_136-fc', 'onnx'),
            ('ch_PP-OCRv5', 'onnx'),
            ('multi_PP-OCRv6_small', 'onnx'),
            ('japan_PP-OCRv3', 'onnx'),
            ('ch_PP-OCRv5', 'pytorch'),
        }
        fake_cnocr = types.ModuleType('cnocr')
        fake_cnocr.REC_AVAILABLE_MODELS = types.SimpleNamespace(all_models=lambda: models)

        with patch.dict(sys.modules, {'cnocr': fake_cnocr}):
            onnx_models = ocr_config.available_pet_recognition_models('onnx')
            pytorch_models = ocr_config.available_pet_recognition_models('pytorch')

        self.assertEqual(onnx_models, (
            'densenet_lite_136-gru', 'number-densenet_lite_136-fc',
            'ch_PP-OCRv5', 'multi_PP-OCRv6_small', 'japan_PP-OCRv3',
        ))
        self.assertEqual(pytorch_models, ())
        self.assertNotIn('scene-densenet_lite_246-gru_base', onnx_models)
        self.assertNotIn('densenet_lite_666-gru_large', onnx_models)

    def test_available_free_detection_models_are_filtered_by_backend(self):
        models = {
            ('db_shufflenet_v2', 'onnx'),
            ('ch_PP-OCRv5_det', 'onnx'),
            ('multi_PP-OCRv6_det_small', 'onnx'),
        }
        fake_cnocr = types.ModuleType('cnocr')
        fake_cnocr.DET_AVAILABLE_MODELS = types.SimpleNamespace(all_models=lambda: models)

        with patch.dict(sys.modules, {'cnocr': fake_cnocr}):
            onnx_models = ocr_config.available_detection_models('onnx')
            pytorch_models = ocr_config.available_detection_models('pytorch')

        self.assertEqual(onnx_models, ('naive_det', 'multi_PP-OCRv6_det_small', 'ch_PP-OCRv5_det'))
        self.assertEqual(pytorch_models, ())

    def test_save_detection_model_persists_valid_onnx_choice(self):
        models = {('ch_PP-OCRv5_det', 'onnx'), ('multi_PP-OCRv6_det_small', 'onnx')}
        fake_cnocr = types.ModuleType('cnocr')
        fake_cnocr.DET_AVAILABLE_MODELS = types.SimpleNamespace(all_models=lambda: models)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text('cnocr:\n  det_model_name: ch_PP-OCRv5_det\n  det_model_backend: onnx\n', encoding='utf-8')
            with patch.dict(sys.modules, {'cnocr': fake_cnocr}):
                ocr_config.save_cnocr_detection_model('multi_PP-OCRv6_det_small', path)
            self.assertEqual(ocr_config.load_cnocr_config(path)['det_model_name'],
                             'multi_PP-OCRv6_det_small')

    def test_default_yaml_preserves_configured_models(self):
        config = ocr_config.load_cnocr_config()

        self.assertEqual(config['rec_model_name'], 'densenet_lite_136-gru')
        self.assertEqual(config['det_model_name'], 'ch_PP-OCRv5_det')
        self.assertEqual(config['rec_model_backend'], 'onnx')
        self.assertNotIn('context', config)
        self.assertEqual(config['det_model_backend'], 'onnx')
        self.assertEqual(config['device'], 'gpu')

    def test_saving_gpu_requires_cuda_provider(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text('cnocr:\n  rec_model_name: densenet_lite_136-gru\n', encoding='utf-8')
            with patch.object(ocr_config, 'cuda_provider_available', return_value=False):
                with self.assertRaisesRegex(RuntimeError, 'CUDAExecutionProvider'):
                    ocr_config.save_cnocr_device('gpu', path)

    def test_native_recognizer_uses_cpu_preprocessing_and_cuda_inference(self):
        engine = object()
        constructor = Mock(return_value=engine)
        fake_cnocr = types.ModuleType('cnocr')
        fake_cnocr.CnOcr = constructor
        fake_cnocr.REC_AVAILABLE_MODELS = types.SimpleNamespace(CNOCR_SPACE='native', get_space=lambda *_: 'native')
        fake_ort = types.SimpleNamespace(preload_dlls=Mock())

        with patch.dict(sys.modules, {'cnocr': fake_cnocr, 'onnxruntime': fake_ort}), patch.object(
            ocr_config, 'load_cnocr_config', return_value={
                'rec_model_name': 'densenet_lite_136-gru', 'det_model_name': 'ch_PP-OCRv5_det',
                'rec_model_backend': 'onnx', 'det_model_backend': 'onnx', 'device': 'cpu',
            },
        ), patch.object(ocr_config, 'cuda_provider_available', return_value=True):
            ocr_config.create_cnocr_engine()

        options = constructor.call_args.kwargs
        self.assertEqual(options['context'], 'cpu')
        self.assertEqual(options['rec_more_configs']['ort_providers'], ['CUDAExecutionProvider'])
        self.assertTrue(options['det_more_configs']['engine_cfg']['use_cuda'])

    def test_pet_name_confidence_defaults_and_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.yaml'
            path.write_text('cnocr: {}\n', encoding='utf-8')
            self.assertEqual(ocr_config.load_pet_name_confidence(path), 0.80)
            ocr_config.save_pet_name_confidence('0.67', path)
            self.assertEqual(ocr_config.load_pet_name_confidence(path), 0.67)
            for invalid in ('nan', 'inf', -0.01, 1.01, True):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    ocr_config.save_pet_name_confidence(invalid, path)
            self.assertEqual(ocr_config.load_pet_name_confidence(path), 0.67)

    def test_custom_options_and_relative_model_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / 'config.yaml'
            config_path.write_text(
                'cnocr:\n'
                '  rec_model_name: custom_rec\n'
                '  det_model_name: ch_PP-OCRv5_det\n'
                '  cand_alphabet: "0123456789"\n'
                '  rec_model_fp: models/recognizer.onnx\n'
                '  det_more_configs:\n'
                '    box_score_thresh: 0.4\n',
                encoding='utf-8',
            )

            config = ocr_config.load_cnocr_config(config_path)

        self.assertEqual(config['rec_model_name'], 'custom_rec')
        self.assertEqual(config['det_model_name'], 'ch_PP-OCRv5_det')
        self.assertNotIn('context', config)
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
        fake_cnocr.REC_AVAILABLE_MODELS = types.SimpleNamespace(CNOCR_SPACE='native', get_space=lambda *_: 'pp')
        fake_ort = types.SimpleNamespace(preload_dlls=Mock())
        expected_options = {
            'rec_model_name': 'custom_rec',
            'det_model_name': 'multi_PP-OCRv6_det_small',
            'rec_model_backend': 'onnx',
            'det_model_backend': 'onnx',
            'context': 'gpu',
            'rec_more_configs': {'engine_cfg': {'use_cuda': True}},
            'det_more_configs': {'box_thresh': 0.4, 'engine_cfg': {'use_cuda': True}},
        }

        with patch.dict(sys.modules, {'cnocr': fake_cnocr, 'onnxruntime': fake_ort}), patch.object(
            ocr_config, 'load_cnocr_config', return_value={
                'rec_model_name': 'custom_rec', 'det_model_name': 'multi_PP-OCRv6_det_small',
                'rec_model_backend': 'pytorch', 'det_model_backend': 'pytorch', 'context': 'cuda:0',
                'det_more_configs': {'box_thresh': 0.4},
            },
        ), patch.object(ocr_config, 'cuda_provider_available', return_value=True):
            result = ocr_config.create_cnocr_engine()

        self.assertIs(result, engine)
        constructor.assert_called_once_with(**expected_options)


if __name__ == '__main__':
    unittest.main()