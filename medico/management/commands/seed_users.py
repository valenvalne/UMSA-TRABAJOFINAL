import os
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Crea usuarios autorizados en Django usando User.objects.create_user() desde argumentos o variables de entorno."

    def add_arguments(self, parser):
        parser.add_argument("--email", type=str, help="Correo electrónico del usuario a crear.")
        parser.add_argument("--password", type=str, help="Contraseña en texto plano a hashear con create_user().")
        parser.add_argument("--staff", action="store_true", help="Marcar el usuario como staff.")

    def handle(self, *args, **options):
        User = get_user_model()
        candidates = []

        if options.get("email") and options.get("password"):
            candidates.append({
                "email": options["email"].strip().lower(),
                "password": options["password"],
                "is_staff": bool(options.get("staff")),
            })
        else:
            for prefix, is_staff in (("UMSA_ADMIN", True), ("UMSA_STAFF", True)):
                env_email = os.environ.get(f"{prefix}_EMAIL", "").strip().lower()
                env_pass = os.environ.get(f"{prefix}_PASSWORD", "").strip()
                if env_email and env_pass:
                    candidates.append({
                        "email": env_email,
                        "password": env_pass,
                        "is_staff": is_staff,
                    })

        if not candidates:
            self.stdout.write("Sin credenciales configuradas para seed_users; no se crearon usuarios.")
            return

        for spec in candidates:
            email = spec["email"]
            if User.objects.filter(username=email).exists() or User.objects.filter(email__iexact=email).exists():
                self.stdout.write(f"Usuario ya existente: {email}")
                continue

            User.objects.create_user(
                username=email,
                email=email,
                password=spec["password"],
                is_staff=spec["is_staff"],
            )
            self.stdout.write(self.style.SUCCESS(f"Usuario creado con contraseña hasheada: {email}"))
