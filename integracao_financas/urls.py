from django.urls import re_path

from . import views

urlpatterns = [
    re_path(r'^despesas/(?P<ref>[^/]+)/?$', views.despesa, name='financas_despesa'),
]
