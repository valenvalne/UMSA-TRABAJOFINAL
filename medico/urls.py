from django.urls import path
from . import views

urlpatterns = [
    path('', views.inicio, name='inicio'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('crear-turno/', views.crear_turno, name='crear_turno'),
    path('api/turnos/consultar/', views.consultar_turnos_api, name='consultar_turnos_api'),
    path('api/turnos/cancelar/', views.cancelar_turno_api, name='cancelar_turno_api'),
    path('api/turnos/reprogramar/', views.reprogramar_turno_api, name='reprogramar_turno_api'),
]
