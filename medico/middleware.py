from django.shortcuts import redirect


class AuthRequiredMiddleware:
    """
    Middleware que restringe el acceso a las vistas privadas hasta que
    el usuario haya iniciado sesión mediante django.contrib.auth.
    """

    PUBLIC_PREFIXES = (
        '/login/',
        '/static/',
        '/media/',
        '/admin/',
        '/api/',
        '/sitio/',
        '/turnos/',
        '/kiosco/',
        '/crear-turno/',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info

        if path == '/kiosco.html' or path.startswith(self.PUBLIC_PREFIXES):
            return self.get_response(request)

        if not (request.user.is_authenticated and request.user.is_active):
            return redirect('/login/')

        return self.get_response(request)
