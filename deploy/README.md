# Despliegue de la evolución de glucosa y la depuración

## Frontend

Despliega el checkout completo y sirve API y frontend bajo el mismo origen
HTTPS. FastAPI monta la vista en `/glucose/` cuando el login está habilitado
y el checkout incluye `frontend/`. Agrega el origen exacto, incluido el
puerto si corresponde, a `GLUCOVIDA_ALLOWED_ORIGINS`. Para verificar en
desarrollo, abre esa ruta e inicia sesión con una cuenta local activa y
autorización de salud vigente. El backend mantiene su puerta de producción.

## CU07 en un servidor Linux con systemd

La plantilla presupone un checkout en `/opt/glucovida`, un entorno virtual
en `backend/.venv` y una cuenta de servicio `glucovida`. Ajusta esas rutas y
la cuenta al servidor, aplica las migraciones y registra el `DATABASE_URL`
del destino en `/etc/glucovida/purge.env` con permisos de lectura restringidos.
Usa una base dedicada al entorno correspondiente y revisa la política de
retención antes de habilitar el temporizador.

```sh
sudo install -m 0644 deploy/systemd/glucovida-purge.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/glucovida-purge.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now glucovida-purge.timer
systemctl list-timers glucovida-purge.timer
journalctl -u glucovida-purge.service
```

El temporizador procesa hasta 1.000 registros vencidos por hora. Systemd
ejecuta una pasada al volver a arrancar si se omitió una ejecución durante
el apagado. El servicio registra el total depurado y los fallos en el journal.
El siguiente intervalo vuelve a intentar el trabajo pendiente.
