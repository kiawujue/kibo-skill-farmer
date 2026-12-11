"""Load shared CnOCR settings and construct a configured OCR engine."""

from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import yaml


ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / 'config.yaml'
DEFAULT_PET_NAME_CONFIDENCE = 0.80

_CN_OCR_DEFAULTS: dict[str, Any] = {
    'rec_model_name': 'ch_PP-OCRv5',
    'det_model_name': 'ch_PP-OCRv5_det',
    'rec_model_backend': 'onnx',
    'det_model_backend': 'onnx',
    'device': 'gpu',
}
_CN_OCR_ALLOWED = {
    'rec_model_name',
    'det_model_name',
    'cand_alphabet',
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
_DLL_DIRECTORY_HANDLES = []
_PET_RECOGNITION_MODELS = (
    # CnOCR's freely downloadable models. Exclude the documented member-only
    # 246/GRU-base and paid 666/GRU-large model families.
    'densenet_lite_136-gru',
    'scene-densenet_lite_136-gru',
    'doc-densenet_lite_136-gru',
    'number-densenet_lite_136-fc',
    # Free PP-OCR recognizers distributed as ONNX models.
    'ch_PP-OCRv5',
    'ch_PP-OCRv5_server',
    'ch_PP-OCRv4',
    'ch_PP-OCRv4_server',
    'ch_PP-OCRv3',
    'ch_ppocr_mobile_v2.0',
    'multi_PP-OCRv6_tiny',
    'multi_PP-OCRv6_small',
    'multi_PP-OCRv6_medium',
    'en_PP-OCRv3',
    'en_PP-OCRv4',
    'en_number_mobile_v2.0',
    'chinese_cht_PP-OCRv3',
    'japan_PP-OCRv3',
    'korean_PP-OCRv3',
    'latin_PP-OCRv3',
    'arabic_PP-OCRv3',
)
_FREE_DETECTION_MODELS = (
    'multi_PP-OCRv6_det_tiny',
    'multi_PP-OCRv6_det_small',
    'multi_PP-OCRv6_det_medium',
    'ch_PP-OCRv5_det',
    'ch_PP-OCRv5_det_server',
    'ch_PP-OCRv4_det',
    'ch_PP-OCRv4_det_server',
    'ch_PP-OCRv3_det',
    'en_PP-OCRv3_det',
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
    result['rec_model_backend'] = 'onnx'
    result['det_model_backend'] = 'onnx'
    result.pop('context', None)
    result['device'] = 'gpu'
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


def validate_pet_name_confidence(value) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        threshold = float(value)
        if 0 <= threshold <= 1:
            return threshold
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError('宠物名称置信度阈值必须是 0 到 1 之间的数值。')


def load_pet_name_confidence(config_path: str | Path = CONFIG_PATH) -> float:
    config = _read_config(Path(config_path).expanduser().resolve())
    return validate_pet_name_confidence(config.get('pet_name_confidence', DEFAULT_PET_NAME_CONFIDENCE))


def save_pet_name_confidence(value, config_path: str | Path = CONFIG_PATH) -> None:
    threshold = validate_pet_name_confidence(value)
    path = Path(config_path).expanduser().resolve()
    config = _read_config(path)
    config['pet_name_confidence'] = threshold
    _write_config(path, config)


def cuda_provider_available() -> bool:
    """Return whether the active Python environment can load ONNX CUDA provider."""
    try:
        import onnxruntime
        return 'CUDAExecutionProvider' in onnxruntime.get_available_providers()
    except (ImportError, OSError, RuntimeError):
        return False


def save_cnocr_device(device: str = 'gpu', config_path: str | Path = CONFIG_PATH) -> str:
    """Persist the required GPU-only OCR mode; reject CPU or unavailable CUDA."""
    if device != 'gpu':
        raise ValueError('本程序仅支持 GPU OCR 推理。')
    if not cuda_provider_available():
        raise RuntimeError(
            'GPU OCR 不可用：当前 Python 环境未能加载 CUDAExecutionProvider。'
            '请安装与 ONNX Runtime 版本匹配的 CUDA/cuDNN 运行库。'
        )
    path = Path(config_path).expanduser().resolve()
    config = _read_config(path)
    config['device'] = device
    content = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    stream = NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    return 'gpu'


def available_pet_recognition_models(backend: str) -> tuple[str, ...]:
    """Return freely available recognition models supported by ONNX only."""
    if backend != 'onnx':
        return ()
    from cnocr import REC_AVAILABLE_MODELS

    registered = REC_AVAILABLE_MODELS.all_models()
    return tuple(name for name in _PET_RECOGNITION_MODELS if (name, backend) in registered)


def available_detection_models(backend: str) -> tuple[str, ...]:
    """Return CnOCR's built-in option and supported CnSTD detectors."""
    if backend != 'onnx':
        return ()
    from cnocr import DET_AVAILABLE_MODELS

    registered = DET_AVAILABLE_MODELS.all_models()
    return ('naive_det',) + tuple(
        name for name in _FREE_DETECTION_MODELS if (name, backend) in registered
    )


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
    _write_config(path, config)


def save_cnocr_detection_model(model_name: str, config_path: str | Path = CONFIG_PATH) -> None:
    """Update the detector name in the shared YAML file using atomic replacement."""
    path = Path(config_path).expanduser().resolve()
    config = _read_config(path)
    options = config.setdefault('cnocr', {})
    if options.get('det_model_fp'):
        raise ValueError('配置指定了自定义检测权重，请在 YAML 中切换模型。')
    backend = options.get('det_model_backend', _CN_OCR_DEFAULTS['det_model_backend'])
    if model_name not in available_detection_models(backend):
        raise ValueError(f'当前 CnOCR 和 {backend} 后端不支持选择检测模型 {model_name}。')
    options['det_model_name'] = model_name
    _write_config(path, config)


def _write_config(path, config):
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
        # Windows does not search pip-installed NVIDIA runtime DLL directories
        # automatically. Make CUDA/cuDNN DLLs visible before ONNX Runtime loads.
        import os
        import sys

        if sys.platform == 'win32' and hasattr(os, 'add_dll_directory'):
            site_packages = Path(sys.prefix) / 'Lib' / 'site-packages'
            dll_dirs = (
                site_packages / 'nvidia' / 'cublas' / 'bin',
                site_packages / 'nvidia' / 'cuda_nvrtc' / 'bin',
                site_packages / 'nvidia' / 'cuda_runtime' / 'bin',
                site_packages / 'nvidia' / 'cufft' / 'bin',
                site_packages / 'nvidia' / 'curand' / 'bin',
                site_packages / 'nvidia' / 'nvjitlink' / 'bin',
                site_packages / 'nvidia' / 'cu13' / 'bin',
                site_packages / 'nvidia' / 'cu13' / 'bin' / 'x86_64',
                site_packages / 'nvidia' / 'cudnn' / 'bin',
            )
            for dll_dir in dll_dirs:
                if dll_dir.is_dir():
                    _DLL_DIRECTORY_HANDLES.append(os.add_dll_directory(str(dll_dir)))

        from cnocr import CnOcr, REC_AVAILABLE_MODELS
    except ImportError as error:
        raise RuntimeError(f'CnOCR 导入失败：{error}') from error
    options = load_cnocr_config()
    options['rec_model_backend'] = 'onnx'
    options['det_model_backend'] = 'onnx'
    options.pop('device', None)
    if not cuda_provider_available():
        raise RuntimeError(
            'GPU OCR 初始化失败：当前 Python 环境没有可用的 CUDAExecutionProvider。'
            '请安装匹配的 NVIDIA CUDA/cuDNN 运行库；程序不会回退到 CPU。'
        )
    import onnxruntime

    if sys.platform == 'win32' and hasattr(onnxruntime, 'preload_dlls'):
        onnxruntime.preload_dlls(directory='')
    rec_options = options.setdefault('rec_more_configs', {})
    rec_space = REC_AVAILABLE_MODELS.get_space(options['rec_model_name'], 'onnx')
    native_recognizer = rec_space == REC_AVAILABLE_MODELS.CNOCR_SPACE
    # Native CnOCR uses PyTorch for preprocessing and ONNX Runtime for inference.
    options['context'] = 'cpu' if native_recognizer else 'gpu'
    if native_recognizer:
        rec_options['ort_providers'] = ['CUDAExecutionProvider']
    else:
        rec_options.setdefault('engine_cfg', {})['use_cuda'] = True
    options.setdefault('det_more_configs', {}).setdefault('engine_cfg', {})['use_cuda'] = True
    return CnOcr(**options)