# Prueba de Flow en Render

Crear un Blueprint nuevo en el workspace de Flow. Seleccionar la rama
`codex/flow-staging` y el archivo `render-staging.yaml`. La vista previa
debe mostrar un servicio nuevo, `flowingcrm-staging`, con su propio disco.
Render genera `FLASK_SECRET`. Las credenciales de prueba se guardan en
Environment del servicio nuevo.

## Google y Recurrente

1. Autorizar un correo de Google para probar en `FLOW_SIGNUP_ALLOWED_EMAILS`.
   En Google Cloud, usar un cliente OAuth de tipo aplicación web para el
   entorno de pruebas. Añadir `/auth/google/login/callback` a la URL HTTPS
   de ese servicio y guardar el ID y el secreto en `GOOGLE_CLIENT_ID` y
   `GOOGLE_CLIENT_SECRET` en Render. Si el proyecto OAuth está en modo de
   pruebas y requiere usuarios de prueba, autorizar ese correo ahí también.
2. En Recurrente, crear un sandbox vacío. Guardar su llave
   `sk_test_…` en `FLOW_RECURRENTE_SECRET_KEY`. Registrar
   `https://<host-de-pruebas>/webhooks/recurrente` para `intent.succeeded`
   y los eventos de suscripción. Guardar el secreto de firma `whsec_…`
   como `FLOW_RECURRENTE_WEBHOOK_SECRET` en Render.
3. Registrar una cuenta con Google y completar la configuración inicial
   con datos ficticios. Verificar la fecha de fin de prueba y una plantilla
   editable. En el shell del servicio, adelantar el vencimiento de esa
   cuenta con `python tools/check_flow_signup.py --expire-trial CORREO`.
4. Abrir Tu plan, ir al checkout y comprobar que Recurrente muestre el
   modo de pruebas. Usar una [tarjeta de prueba de Recurrente](https://docs.recurrente.com/guias-espanol/comenzar/primer-pago-de-prueba).
   Confirmar la entrega del webhook, el plan activo y el regreso al panel.

## Carga

Ejecutar `python tools/check_flow_signup.py --load-only` desde el shell
del servicio de pruebas. El comando arranca Gunicorn en loopback en esa
instancia, con ocho hilos y un directorio temporal bajo su disco. Arranca
100 registros con identidades sintéticas, suelta los callbacks juntos y
comprueba que queden 100 cuentas distintas, 100 configuraciones y 800
plantillas. Registrar tiempo total, percentil 95 y errores. La corrida
mide Flow y el disco del servicio con Google simulado.
