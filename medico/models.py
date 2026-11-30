from django.db import models


class Turno(models.Model):
    registro = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha y Hora de Registro"
    )
    id_turno = models.CharField(
        max_length=50,
        unique=True,
        verbose_name="ID Turno"
    )
    nombre = models.CharField(
        max_length=150,
        verbose_name="Nombre y Apellido"
    )
    dni = models.CharField(
        max_length=20,
        verbose_name="DNI"
    )
    telefono = models.CharField(
        max_length=50,
        verbose_name="Telefono"
    )
    especialidad = models.CharField(
        max_length=100,
        verbose_name="Especialidad"
    )
    profesional = models.CharField(
        max_length=100,
        verbose_name="Profesional"
    )
    fecha = models.DateField(
        verbose_name="Fecha del Turno"
    )
    hora = models.TimeField(
        verbose_name="Hora del Turno"
    )
    estado = models.CharField(
        max_length=20,
        choices=[
            ("Pendiente", "Pendiente"),
            ("Confirmado", "Confirmado"),
            ("Cancelado", "Cancelado"),
        ],
        default="Pendiente",
        verbose_name="Estado"
    )
    orden_medica = models.ImageField(
        upload_to="ordenes/",
        blank=True,
        null=True,
        verbose_name="Orden Médica"
    )
    latitud = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        blank=True,
        null=True,
        verbose_name="Latitud"
    )
    longitud = models.DecimalField(
        max_digits=9,
        decimal_places=6,
        blank=True,
        null=True,
        verbose_name="Longitud"
    )

    class Meta:
        verbose_name = "Turno"
        verbose_name_plural = "Turnos"
        ordering = ["-registro"]

    def __str__(self):
        return f"{self.id_turno} - {self.nombre} ({self.fecha} {self.hora})"
