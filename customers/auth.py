from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend


class EmailBackend(ModelBackend):
    """Вход по email. Имя пользователя хранит тот же email в нижнем регистре."""

    def authenticate(self, request, username=None, password=None, **kwargs):
        if not username or not password:
            return None
        User = get_user_model()
        user = User.objects.filter(username__iexact=username.strip()).first() or \
            User.objects.filter(email__iexact=username.strip()).first()
        if user and user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None
