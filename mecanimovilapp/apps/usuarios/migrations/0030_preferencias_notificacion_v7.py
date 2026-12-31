from datetime import time
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('usuarios', '0029_acceso_codigo_invitaciones_permisos'),
    ]

    operations = [
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_enlace_abierto',
            field=models.BooleanField(default=False, help_text='Push cuando el cliente abre el enlace de la cotización.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_aprobacion',
            field=models.BooleanField(default=True, help_text='Push cuando el cliente aprueba o rechaza (incluye aprobaciones parciales).'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_solicitud_hora',
            field=models.BooleanField(default=True, help_text='Push cuando el cliente pide una hora.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_trabajo_extra',
            field=models.BooleanField(default=True, help_text='Push cuando se aprueba o rechaza un trabajo extra.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_pago',
            field=models.BooleanField(default=True, help_text='Push cuando se recibe un pago.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='aviso_trabajo_asignado',
            field=models.BooleanField(default=True, help_text='Push al mecánico cuando se le asigna un trabajo.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='silencio_activo',
            field=models.BooleanField(default=False, help_text='Retrasa los push dentro del horario de silencio.'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='silencio_desde',
            field=models.TimeField(default=time(20, 0), help_text='Inicio del horario de silencio (hora de Chile).'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='silencio_hasta',
            field=models.TimeField(default=time(8, 0), help_text='Fin del horario de silencio (hora de Chile).'),
        ),
        migrations.AddField(
            model_name='preferenciasnotificacion',
            name='ocultar_bloqueada',
            field=models.BooleanField(default=False, help_text='El push solo dice que hay una actualización del taller.'),
        ),
    ]
