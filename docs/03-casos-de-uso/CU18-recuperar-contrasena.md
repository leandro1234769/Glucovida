# CU18. Recuperar contraseña

**Actor.** Persona que perdió el acceso a una cuenta activa con correo verificado.

1. La persona solicita un enlace mediante `POST /api/v1/auth/password-recovery` con su correo. El backend valida el origen, normaliza la dirección y devuelve un `202` genérico, también para correos inexistentes o limitados por cuenta.
2. Para una cuenta elegible, el backend invalida el enlace anterior, guarda el hash del nuevo token y envía el correo. El token vence a los 30 minutos y viaja en el fragmento del enlace.
3. La interfaz lee el token, elimina el fragmento de la URL y obtiene el estado CSRF. Envía `token` y `new_password` a `POST /api/v1/auth/password-recovery/confirm`.
4. El backend valida origen, CSRF y token. En una transacción consume el token, reemplaza la contraseña, incrementa la versión de autenticación, revoca las sesiones y tokens pendientes y registra el evento en auditoría. Devuelve `204` y limpia las cookies.
5. Los enlaces vencidos, usados o revocados reciben `401`. Un exceso de solicitudes por IP devuelve `429` con `Retry-After`. La recuperación no activa cuentas pendientes de verificación.

El flujo está habilitado en desarrollo y pruebas bajo la configuración de autenticación local.

[Contrato HTTP, secciones 5.8 y 5.9](../05-arquitectura-autenticacion/03-contratos-API-y-especificacion-endpoints.md) · [Políticas de expiración y límites](../05-arquitectura-autenticacion/02-politicas-expiracion-y-rate-limiting.md)
