# Despliegue horizontal de GrapeSense en Render

Esta guía migra la instalación existente sin perder modelos. La arquitectura final utiliza:

- un Render Web Service Docker sin estado, capaz de ejecutar varias instancias;
- Render Postgres con PgBouncer;
- un Render Background Worker para entrenamientos;
- un bucket S3-compatible para los archivos Joblib;
- PostgreSQL como fuente de datos, metadatos, caché climática y cola durable.

La aplicación continúa disponible en <https://grapesense.onrender.com/>. React sigue compilado dentro de la imagen para mantener una sola URL pública. Separarlo en un sitio estático es una optimización opcional y no es necesaria para escalar horizontalmente.

## Por qué la migración tiene dos etapas

Los modelos existentes se encuentran en el disco `/var/data/models`. El disco no debe retirarse hasta copiarlos al bucket. Por eso existen dos Blueprints:

- `render.yaml`: transición segura; agrega S3, PgBouncer y el worker, pero conserva el disco;
- `render-horizontal.yaml`: configuración final sin disco, apta para varias instancias.

No sincronizar la configuración final antes de ejecutar `migrar-almacen` y verificar sus resultados.

## 1. Verificación local

```bash
./scripts/verificar_proyecto.sh
git diff --check
git status --short
```

No deben publicarse `.env`, credenciales, respaldos ni modelos particulares.

## 2. Crear el almacenamiento de objetos

Crear un bucket privado en Amazon S3, Cloudflare R2 u otro proveedor compatible. Las credenciales deben permitir, como mínimo, leer, escribir y eliminar objetos bajo el prefijo `grapesense/modelos/`.

Variables requeridas:

```text
MODEL_STORAGE_BACKEND=s3
MODEL_STORAGE_BUCKET=<nombre-del-bucket>
MODEL_STORAGE_PREFIX=grapesense/modelos
AWS_DEFAULT_REGION=auto
AWS_ACCESS_KEY_ID=<credencial>
AWS_SECRET_ACCESS_KEY=<secreto>
```

Para Cloudflare R2 u otro endpoint compatible también se agrega:

```text
MODEL_STORAGE_ENDPOINT_URL=https://<account-id>.r2.cloudflarestorage.com
MODEL_STORAGE_ADDRESSING_STYLE=path
```

Nunca guardar estos valores en Git. `render.yaml` declara los secretos con `sync: false` para solicitarlos desde el panel.

Antes de migrar cualquier modelo, comprobar las credenciales desde **Shell**:

```bash
python -m app.backend.ml.entrenamiento_bodega verificar-almacen
```

El comando crea un objeto temporal, lo descarga, compara su contenido y lo elimina. Debe responder con `"ok": true`. Esta prueba es más fuerte que `/api/health`, que solamente informa si la configuración está presente.

## 3. Primera sincronización: etapa de migración

Sincronizar `render.yaml`. Render realizará los siguientes cambios:

1. conservará el web service y su disco actual;
2. activará PgBouncer para PostgreSQL;
3. conectará la aplicación mediante `connectionPoolString` y usará
   `connectionString` solamente para la preparación del esquema;
4. ejecutará `preparar-produccion` una sola vez antes de iniciar las réplicas;
5. creará `grapesense-worker` con una imagen Python independiente;
6. configurará el almacenamiento compartido.

La activación de PgBouncer puede reiniciar PostgreSQL durante algunos minutos. Realizarla fuera de una demostración o de una carga de datos importante.

Comprobar:

```text
https://grapesense.onrender.com/api/health
```

La respuesta debe incluir:

```json
{
  "status": "ok",
  "database": "connected",
  "model_storage": {
    "backend": "s3",
    "configured": true,
    "shared": true
  }
}
```

## 4. Migrar los modelos del disco a S3

Abrir **Shell** en el servicio web `grapesense` y ejecutar:

```bash
python -m app.backend.ml.entrenamiento_bodega migrar-almacen
```

Para limitar la operación a una bodega:

```bash
python -m app.backend.ml.entrenamiento_bodega migrar-almacen --bodega 1
```

El comando:

1. busca los modelos registrados con rutas locales;
2. conserva el modelo base incluido en la imagen;
3. copia cada modelo particular al bucket;
4. actualiza `modelos_bodega.ruta_artefacto` a una URI `s3://...`;
5. informa cualquier archivo que ya no se encuentre en el disco.

No elimina el archivo original. Esto permite volver atrás mientras se valida la migración.

Listar los modelos y comprobar sus referencias:

```bash
python -m app.backend.ml.entrenamiento_bodega bodegas
python -m app.backend.ml.entrenamiento_bodega listar --bodega 1
```

Luego realizar una predicción y abrir el análisis del modelo activo. También conviene iniciar un entrenamiento de prueba y confirmar en los logs de `grapesense-worker` la secuencia:

```text
pendiente → entrenando → completado
```

## 5. Pasar a la configuración horizontal

Sólo después de verificar todos los modelos:

1. reemplazar el contenido de `render.yaml` por la definición verificada de `render-horizontal.yaml` y publicar ese cambio;
2. sincronizar el Blueprint;
3. confirmar que el web service ya no tiene un disco asociado;
4. mantener inicialmente `numInstances: 1`;
5. repetir predicciones, análisis y entrenamiento;
6. aumentar manualmente a dos instancias desde **Compute → Manual Scaling**.

El balanceador de Render distribuirá las solicitudes. Todas las instancias utilizarán la misma base y el mismo bucket. El modelo activo se descarga una vez en la caché efímera de cada proceso.

Si el workspace posee un plan compatible con autoscaling, `numInstances` puede reemplazarse por:

```yaml
scaling:
  minInstances: 1
  maxInstances: 3
  targetCPUPercent: 65
  targetMemoryPercent: 70
```

No activar autoscaling antes de completar pruebas con dos instancias manuales.

## 6. Funcionamiento del entrenamiento

La API no entrena dentro de la petición web. Al solicitar un entrenamiento:

1. FastAPI inserta un registro `pendiente` en `entrenamientos_modelo`;
2. el worker reclama un trabajo mediante `FOR UPDATE SKIP LOCKED`;
3. el estado pasa a `entrenando`;
4. el worker lee las muestras desde PostgreSQL y entrena el candidato;
5. publica el Joblib en S3 y guarda las métricas en PostgreSQL;
6. el estado pasa a `completado`.

Si un worker se interrumpe, el trabajo puede recuperarse después de `TRAINING_STALE_MINUTES`. Después de tres interrupciones queda en error para evitar reintentos infinitos. El modelo activo anterior nunca se reemplaza automáticamente.

## 7. Operación y respaldo

- PostgreSQL debe utilizar un plan pago apropiado para datos de clientes.
- Mantener backups verificables de PostgreSQL.
- Habilitar versionado o política de recuperación en el bucket.
- Mantener aplicación, worker y PostgreSQL en la misma región de Render.
- Revisar CPU, memoria, conexiones, tiempos de respuesta y errores de Open-Meteo.
- Aumentar primero el plan de PostgreSQL si la base se convierte en el cuello de botella.
- No activar automáticamente un candidato sin revisar sus métricas.

La persistencia y el respaldo son conceptos diferentes: PostgreSQL y S3 mantienen la información fuera de las réplicas web, pero igualmente deben existir copias y procedimientos de restauración.

Cada worker y cada réplica web adicional se factura como una instancia independiente. El bucket también puede cobrar almacenamiento y transferencia. Antes de aumentar `numInstances`, revisar los precios vigentes y medir si CPU, memoria o PostgreSQL justifican el cambio.

## 8. Desarrollo local

Sin variables S3, GrapeSense usa `MODEL_STORAGE_BACKEND=local`. El comando:

```bash
./app/iniciar.sh
```

inicia el worker local y Uvicorn. Para ejecutar cada proceso por separado:

```bash
python -m app.backend.worker
uvicorn app.backend.api:app --host 127.0.0.1 --port 8000
```

## 9. Lista de aceptación horizontal

- `/api/health` informa `model_storage.shared: true`;
- el web service no tiene disco persistente;
- existen al menos dos instancias web durante la prueba;
- ambas consultan PostgreSQL mediante PgBouncer;
- una predicción conserva el modelo y la versión utilizada;
- el análisis carga correctamente un modelo desde S3;
- el worker completa un entrenamiento aunque la API se redespliegue;
- reiniciar una réplica web no elimina datos ni modelos;
- se verificó la restauración de PostgreSQL y la recuperación de un objeto del bucket.
