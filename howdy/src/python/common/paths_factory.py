from . import paths
from pathlib import PurePath

models = [
	"shape_predictor_5_face_landmarks.dat",
	"mmod_human_face_detector.dat",
	"dlib_face_recognition_resnet_model_v1.dat",
]


def dlib_data_dir_path() -> str:
	return str(paths.dlib_data_dir)


def openvino_data_dir_path() -> str:
	return str(paths.openvino_data_dir)


def openvino_cache_dir_path() -> str:
	return str(paths.openvino_cache_dir)


def npu_driver_path() -> str:
	"""The driver of the NPU, there only if the build links it"""
	return str(paths.openvino_runtime_dir / "libze_intel_npu.so")


def shape_predictor_5_face_landmarks_path() -> str:
	return str(paths.dlib_data_dir / models[0])


def mmod_human_face_detector_path() -> str:
	return str(paths.dlib_data_dir / models[1])


def dlib_face_recognition_resnet_model_v1_path() -> str:
	return str(paths.dlib_data_dir / models[2])


def user_model_path(user: str) -> str:
	return str(paths.user_models_dir / f"{user}.dat")


def config_file_path() -> str:
	return str(paths.config_dir / "config.ini")


def snapshots_dir_path() -> PurePath:
	return paths.log_path / "snapshots"


def snapshot_path(snapshot: str) -> str:
	return str(snapshots_dir_path() / snapshot)


def credentials_socket_path() -> str:
	return str(paths.credentials_socket)


def user_models_dir_path() -> PurePath:
	return paths.user_models_dir


def logo_path() -> str:
	return str(paths.data_dir / "assets/logo.png")


def logo_popup_path() -> str:
	return str(paths.data_dir / "assets/logo_popup.png")
