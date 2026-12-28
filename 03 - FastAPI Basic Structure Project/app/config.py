from decouple import config

# Database
DATABASE_URL = config("DATABASE_URL", default="sqlite:///./test.db")

# Security
ENVIRONMENT = config("ENVIRONMENT", default="development")
SECRET_KEY = config("SECRET_KEY", default="your-secret-key-here")
if ENVIRONMENT.lower() == "production" and SECRET_KEY == "your-secret-key-here":
    raise RuntimeError("Set a strong SECRET_KEY in production")
ALGORITHM = config("ALGORITHM", default="HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = config("ACCESS_TOKEN_EXPIRE_MINUTES", default=30, cast=int)

# API
API_V1_STR = "/api/v1"
PROJECT_NAME = config("PROJECT_NAME", default="FastAPI Best Practice")

# CORS
BACKEND_CORS_ORIGINS = [
    o.strip()
    for o in config("CORS_ORIGINS", default="http://localhost:3000,http://localhost:8000,http://localhost:8080").split(",")
    if o.strip()
]
