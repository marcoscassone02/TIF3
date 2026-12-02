"""Almacenamiento compartido y caché local de artefactos de modelos.

En desarrollo se utiliza el sistema de archivos. En producción, el backend
``s3`` permite que todas las réplicas web y los workers accedan a los mismos
artefactos sin depender de un disco montado en una instancia concreta.
"""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from threading import Lock
from urllib.parse import urlparse
import os
import re
import shutil
import tempfile
import uuid


BACKEND_ROOT = Path(__file__).resolve().parents[1]
LOCAL_MODELS_DIR = Path(os.getenv("MODEL_STORAGE_DIR", BACKEND_ROOT / "modelos"))
MODEL_CACHE_DIR = Path(os.getenv("MODEL_CACHE_DIR", "/tmp/grapesense-modelos"))
_download_lock = Lock()


class ModelStorageError(RuntimeError):
    """La configuración o una operación del almacén de modelos falló."""


class ModelArtifactNotFound(FileNotFoundError):
    """El artefacto registrado no existe en el almacén configurado."""


def storage_backend():
    configured = os.getenv("MODEL_STORAGE_BACKEND", "").strip().lower()
    if configured:
        if configured not in {"local", "s3"}:
            raise ModelStorageError("MODEL_STORAGE_BACKEND debe ser 'local' o 's3'")
        return configured
    return "s3" if os.getenv("MODEL_STORAGE_BUCKET") else "local"


def storage_status():
    backend = storage_backend()
    bucket = os.getenv("MODEL_STORAGE_BUCKET", "").strip()
    return {
        "backend": backend,
        "configured": backend == "local" or bool(bucket),
        "bucket": bucket or None,
        "shared": backend == "s3" and bool(bucket),
    }


def verify_storage():
    """Comprueba escritura, lectura y eliminación sin conservar el objeto de prueba."""
    backend = storage_backend()
    if backend == "local":
        LOCAL_MODELS_DIR.mkdir(parents=True, exist_ok=True)
        payload = os.urandom(32)
        with tempfile.NamedTemporaryFile(dir=LOCAL_MODELS_DIR, delete=True) as temporary:
            temporary.write(payload)
            temporary.flush()
            temporary.seek(0)
            if temporary.read() != payload:
                raise ModelStorageError("El almacén local no devolvió el contenido esperado")
        return {"backend": "local", "ok": True, "shared": False}

    settings = _s3_settings()
    prefix = f"{settings['prefix']}/" if settings["prefix"] else ""
    key = f"{prefix}.verificacion/{uuid.uuid4().hex}.bin"
    payload = os.urandom(32)
    client = _s3_client()
    try:
        client.put_object(
            Bucket=settings["bucket"],
            Key=key,
            Body=payload,
            ContentType="application/octet-stream",
        )
        response = client.get_object(Bucket=settings["bucket"], Key=key)
        try:
            downloaded = response["Body"].read()
        finally:
            response["Body"].close()
        if downloaded != payload:
            raise ModelStorageError("El bucket no devolvió el contenido esperado")
    finally:
        client.delete_object(Bucket=settings["bucket"], Key=key)
    return {
        "backend": "s3",
        "ok": True,
        "shared": True,
        "bucket": settings["bucket"],
        "prefix": settings["prefix"],
    }


def _safe_component(value):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value)).strip("._") or "modelo"


def _s3_settings():
    bucket = os.getenv("MODEL_STORAGE_BUCKET", "").strip()
    if not bucket:
        raise ModelStorageError(
            "MODEL_STORAGE_BUCKET es obligatorio cuando MODEL_STORAGE_BACKEND=s3"
        )
    return {
        "bucket": bucket,
        "prefix": os.getenv("MODEL_STORAGE_PREFIX", "grapesense/modelos").strip("/"),
        "endpoint_url": os.getenv("MODEL_STORAGE_ENDPOINT_URL", "").strip() or None,
        "region_name": os.getenv("AWS_DEFAULT_REGION", "").strip() or None,
    }


@lru_cache(maxsize=1)
def _s3_client():
    try:
        import boto3
        from botocore.config import Config
    except ImportError as error:
        raise ModelStorageError(
            "El backend S3 requiere instalar boto3 desde requirements.txt"
        ) from error

    settings = _s3_settings()
    config = Config(
        retries={"total_max_attempts": 4, "mode": "standard"},
        connect_timeout=5,
        read_timeout=60,
        max_pool_connections=20,
        signature_version="s3v4",
        s3={"addressing_style": os.getenv("MODEL_STORAGE_ADDRESSING_STYLE", "auto")},
    )
    return boto3.client(
        "s3",
        endpoint_url=settings["endpoint_url"],
        region_name=settings["region_name"],
        config=config,
    )


def _model_key(bodega_id, version):
    settings = _s3_settings()
    prefix = f"{settings['prefix']}/" if settings["prefix"] else ""
    return f"{prefix}bodega_{int(bodega_id)}/{_safe_component(version)}.joblib"


def _parse_s3_uri(reference):
    parsed = urlparse(str(reference))
    if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.strip("/"):
        raise ModelStorageError(f"Referencia de modelo S3 inválida: {reference}")
    return parsed.netloc, parsed.path.lstrip("/")


def _cache_path(reference):
    digest = sha256(str(reference).encode("utf-8")).hexdigest()
    return MODEL_CACHE_DIR / f"{digest}.joblib"


def publish_artifact(source, bodega_id, version):
    """Publica un Joblib inmutable y devuelve la referencia persistente."""
    source = Path(source)
    if not source.is_file():
        raise ModelArtifactNotFound(f"No existe el artefacto temporal {source}")

    if storage_backend() == "local":
        destination = LOCAL_MODELS_DIR / f"bodega_{int(bodega_id)}" / f"{_safe_component(version)}.joblib"
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            shutil.copy2(source, temporary_path)
            os.replace(temporary_path, destination)
        finally:
            temporary_path.unlink(missing_ok=True)
        return str(destination)

    settings = _s3_settings()
    key = _model_key(bodega_id, version)
    extra_args = {"ContentType": "application/octet-stream"}
    encryption = os.getenv("MODEL_STORAGE_SSE", "").strip()
    if encryption:
        extra_args["ServerSideEncryption"] = encryption
    _s3_client().upload_file(
        str(source), settings["bucket"], key, ExtraArgs=extra_args,
    )
    reference = f"s3://{settings['bucket']}/{key}"
    cache = _cache_path(reference)
    cache.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, cache)
    return reference


def materialize_artifact(reference):
    """Devuelve una ruta local; descarga una referencia S3 una sola vez."""
    reference = str(reference)
    if not reference.startswith("s3://"):
        path = Path(reference)
        if not path.is_file():
            raise ModelArtifactNotFound(f"No se encuentra el modelo {reference}")
        return path

    destination = _cache_path(reference)
    if destination.is_file():
        return destination
    bucket, key = _parse_s3_uri(reference)
    from botocore.exceptions import ClientError

    with _download_lock:
        if destination.is_file():
            return destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(".download")
        try:
            _s3_client().download_file(bucket, key, str(temporary))
            os.replace(temporary, destination)
        except ClientError as error:
            temporary.unlink(missing_ok=True)
            response = getattr(error, "response", {})
            code = str(response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                raise ModelArtifactNotFound(
                    f"No existe el artefacto {reference}"
                ) from error
            raise
    return destination


def artifact_exists(reference):
    reference = str(reference)
    if not reference.startswith("s3://"):
        return Path(reference).is_file()
    bucket, key = _parse_s3_uri(reference)
    from botocore.exceptions import ClientError

    try:
        _s3_client().head_object(Bucket=bucket, Key=key)
        return True
    except ClientError as error:
        response = getattr(error, "response", {})
        code = str(response.get("Error", {}).get("Code", ""))
        if code in {"404", "NoSuchKey", "NotFound"}:
            return False
        raise


def delete_artifact(reference):
    """Elimina un artefacto huérfano creado durante una transacción fallida."""
    reference = str(reference)
    if reference.startswith("s3://"):
        bucket, key = _parse_s3_uri(reference)
        _s3_client().delete_object(Bucket=bucket, Key=key)
        _cache_path(reference).unlink(missing_ok=True)
        return
    Path(reference).unlink(missing_ok=True)
