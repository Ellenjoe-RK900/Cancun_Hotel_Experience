# Cancún Hotel Experience

Proyecto educativo de catálogo y reservaciones de hoteles ficticios inspirados en Cancún, desarrollado con Flask, MongoDB Atlas y Bootstrap.

## Funciones
- Registro e inicio de sesión con contraseñas cifradas (hash).
- Administrador con CRUD de hoteles.
- Búsqueda por nombre y zona.
- Reservación simulada con fechas, huéspedes y total estimado.
- Inventario global decrementado de forma atómica al reservar.
- Cancelación e historial de reservaciones.
- API pública: `GET /api/hoteles` y `GET /api/hoteles/<id>`.

## Instalación
1. `python -m venv .venv`
2. Windows PowerShell: `.\.venv\Scripts\Activate.ps1` (si bloquea scripts: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`).
3. `pip install -r requirements.txt`
4. Copia `.env.example` a `.env` y configura `MONGO_URI`, `SECRET_KEY`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`.
5. `python crear_admin.py`
6. `python app.py` y visita `http://127.0.0.1:5000`.
7. Entra con el administrador y agrega hoteles de prueba.

## GitHub y Render
- Verifica que `.env` no se incluya en Git (`git check-ignore .env`).
- Sube el contenido de esta carpeta a un repositorio nuevo.
- Render: Python Web Service, Build Command `pip install -r requirements.txt`, Start Command `gunicorn app:app`.
- Configura las variables `MONGO_URI` y `SECRET_KEY` en Render. El administrador debe haberse creado previamente con `crear_admin.py` contra la misma base Atlas.

## Límites de la demostración
Este proyecto NO consulta hoteles reales, NO cobra pagos y NO ofrece disponibilidad por fecha. El contador `habitaciones` es un inventario global de demostración; no equivale a un calendario de ocupación. La creación de una reserva y la cancelación actualizan dos documentos sin transacción: para uso comercial se deben implementar transacciones MongoDB, controles CSRF, validaciones adicionales, calendario de ocupación, roles y auditoría. No publicar como motor de reservaciones real sin estas mejoras.

## SmartPass — tercer parcial
Conservar `.env` local y variables de Render. Instalar `python -m pip install -r requirements.txt` y ejecutar `python app.py`. La reserva temporal dura 15 segundos; el pase confirmado vence al mediodía de la salida (Cancún). La validación se habilita desde la fecha de entrada. Los pases utilizados no pueden cancelarse. Las reservas confirmadas anteriores reciben folio al consultarlas o abrir el tablero. El estado_pase es independiente del estado de ocupación.

Rutas: POST /hotel/<hotel_id>/reservar, POST /reserva/<reserva_id>/confirmar, GET /verificar-reserva/<token>, GET /admin/escaner, POST /api/validar-pase (JSON token), GET /admin/tablero, GET /api/estadisticas. Las rutas administrativas requieren sesión de administrador. La PWA usa HTTPS o localhost; la cámara requiere permiso y conexión para cargar la biblioteca. La consulta del pase no lo consume. El tablero se actualiza cada 15 segundos.

Pruebas pendientes en entorno real: T01 reserva y MongoDB; T02 datos incompletos; T03 agotado; T04 primer escaneo en fecha de entrada; T05 segundo escaneo; T06 token inexistente; T07 pase vencido; T08 cancelado; T09 cámara denegada; T10 modo avión; T11 móvil; T12 Render. Comparar cinco registros con tablero. No publicar .env. Integrantes: Jorge Pérez Pool y Jesús Mateo Aguilar Dzul (5APV).
