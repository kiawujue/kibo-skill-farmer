"""Load shared CnOCR settings and construct a configured OCR engine."""

from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / 'config.yaml'

_CN_OCR_DEFAULTS: dict[str, Any] = {
    'rec_model_name': 'ch_PP-OCRv5',
    'det_model_name': 'naive_det',
    'rec_model_backend': 'onnx',
}
_CN_OCR_ALLOWED = {
    'rec_model_name',
    'det_model_name',
    'cand_alphabet',
    'context',
    'rec_model_fp',
    'rec_model_backend',
    'rec_vocab_fp',
    'rec_lang_type',
    'rec_more_configs',
    'rec_root',
    'det_model_fp',
    'det_model_backend',
    'det_more_configs',
    'det_root',
}
_PATH_OPTIONS = {'rec_model_fp', 'rec_vocab_fp', 'rec_root', 'det_model_fp', 'det_root'}
_PET_RECOGNITION_MODELS = (
    'ch_PP-OCRv5',
    'ch_PP-OCRv5_server',
    'ch_PP-OCRv4',
    'ch_PP-OCRv4_server',
    'ch_PP-OCRv3',
    'ch_ppocr_mobile_v2.0',
    'multi_PP-OCRv6_tiny',
    'multi_PP-OCRv6_small',
    'multi_PP-OCRv6_medium',
    'densenet_lite_136-gru',
    'scene-densenet_lite_136-gru',
    'doc-densenet_lite_136-gru',
)


def _read_config(path: Path) -> dict[str, Any]:
    try:
        with path.open('r', encoding='utf-8') as stream:
            config = yaml.safe_load(stream)
    except FileNotFoundError:
        if path == CONFIG_PATH.resolve():
            return {}
        raise
    except yaml.YAMLError as error:
        raise ValueError(f'无法解析 OCR 配置文件 {path}：{error}') from error

    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError(f'OCR 配置文件顶层必须是 YAML 映射：{path}')

    options = config.get('cnocr', {})
    if not isinstance(options, dict):
        raise ValueError(f'配置项 cnocr 必须是 YAML 映射：{path}')

    unknown = sorted(set(options) - _CN_OCR_ALLOWED)
    if unknown:
        raise ValueError(f'配置文件中存在不支持的 CnOCR 参数：{", ".join(unknown)}')
    return config


def load_cnocr_config(config_path: str | Path = CONFIG_PATH) -> dict[str, Any]:
    """Read CnOCR kwargs from YAML, preserving existing defaults if omitted."""
    path = Path(config_path).expanduser().resolve()
    config = _read_config(path)
    result = dict(_CN_OCR_DEFAULTS)
    result.update(config.get('cnocr', {}))
    for key in _PATH_OPTIONS:
        value = result.get(key)
        if value is None or value == '':
            result.pop(key, None)
            continue
        model_path = Path(value).expanduser()
        if not model_path.is_absolute():
            model_path = path.parent / model_path
        result[key] = str(model_path.resolve())
    return result


def available_pet_recognition_models(backend: str) -> tuple[str, ...]:
    """Return official, freely available Chinese models registered by this CnOCR."""
    from cnocr.consts import AVAILABLE_MODELS

    registered = AVAILABLE_MODELS.all_models()
    return tuple(name for name in _PET_RECOGNITION_MODELS if (name, backend) in registered)


def save_cnocr_recognition_model(model_name: str, config_path: str | Path = CONFIG_PATH) -> None:
    """Update the model name in the shared YAML file using atomic replacement."""
    path = Path(config_path).expanduser().resolve()
    config = _read_config(path)
    options = config.setdefault('cnocr', {})
    if options.get('rec_model_fp') or options.get('rec_vocab_fp'):
        raise ValueError('配置指定了自定义识别权重或词表，请在 YAML 中切换模型。')
    backend = options.get('rec_model_backend', _CN_OCR_DEFAULTS['rec_model_backend'])
    if model_name not in available_pet_recognition_models(backend):
        raise ValueError(f'当前 CnOCR 和 {backend} 后端不支持选择模型 {model_name}。')
    options['rec_model_name'] = model_name
    content = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    stream = NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def create_cnocr_engine():
    """Create a CnOcr instance with the shared YAML configuration."""
    try:
        from cnocr import CnOcr
    except ImportError as error:
        raise RuntimeError(f'CnOCR 导入失败：{error}') from error
    return CnOcr(**load_cnocr_config())