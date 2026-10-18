"""M4 内存用户表（demo 账号）。TODO(M5+)：替换为独立租户的 Postgres 用户表。"""

USERS = {
    "demo": {
        "user_id": "user_demo",
        "tenant_id": "tenant_demo",
        "password": "demo",  # TODO(M5+)：bcrypt/argon2 哈希
        "roles": ["user"],
    },
}

USERS["admin"] = {
    "user_id": "admin_demo",
    "tenant_id": "tenant_demo",
    "password": "admin",  # TODO(M5+)：bcrypt/argon2 哈希
    "roles": ["user", "admin"],
}
