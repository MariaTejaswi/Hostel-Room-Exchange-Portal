from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend

UserModel = get_user_model()


class RoomLoopModelBackend(ModelBackend):
    """
    Authentication backend that preloads ``institution`` and ``groups``.

    Every authenticated page accesses ``user.institution`` and ``user.primary_role``
    (which checks ``groups``). Preloading both in ``authenticate()`` and
    ``get_user()`` eliminates two sequential database round-trips on login and on
    every dashboard or portal request.
    """

    def authenticate(self, request, username=None, password=None, **kwargs):
        if username is None:
            username = kwargs.get(UserModel.USERNAME_FIELD)
        if username is None or password is None:
            return None
        try:
            user = (
                UserModel._default_manager.select_related("institution")
                .prefetch_related("groups")
                .get(**{UserModel.USERNAME_FIELD: username})
            )
        except UserModel.DoesNotExist:
            # Run the default password hasher once to reduce timing differences.
            UserModel().set_password(password)
            return None
        if user.check_password(password) and self.user_can_authenticate(user):
            return user
        return None

    def get_user(self, user_id):
        try:
            user = (
                UserModel._default_manager.select_related("institution")
                .prefetch_related("groups")
                .get(pk=user_id)
            )
        except UserModel.DoesNotExist:
            return None
        return user if self.user_can_authenticate(user) else None
