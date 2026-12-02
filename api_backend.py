"""
GearTrade API

One FastAPI app that serves both the JSON API (/api/...) and the two web
pages (/ and /dealer). Because the pages are served from the same origin as
the API, the browser needs no CORS setup. ALLOWED_ORIGINS is only for other
clients, such as a future Expo phone app's dev server.

Environment:
  DATABASE_URL     Postgres connection string (required)
  UPLOAD_DIR       where car photos are stored (default ./uploads). On a host,
                   point this at a persistent volume or photos vanish on redeploy.
  ALLOWED_ORIGINS  comma-separated extra origins allowed to call the API
  ADMIN_USERNAMES  comma-separated usernames that can open /admin to review
                   reports and support requests
  SUPPORT_EMAIL    contact address shown on /support (optional)
  PORT             port to listen on (default 8000)
"""
import os
import secrets
import hashlib
import re
import bcrypt
from pathlib import Path
from typing import Optional
from datetime import datetime, timedelta
from math import radians, sin, cos, sqrt, atan2

import psycopg2
import psycopg2.extras
from better_profanity import profanity
from fastapi import FastAPI, HTTPException, Depends, status, UploadFile, File, Form, WebSocket, WebSocketDisconnect, Header
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr, Field, field_validator

# ============== CONFIG ==============

DATABASE_URL = os.environ.get('DATABASE_URL')
BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", BASE_DIR / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_PHOTO_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "heic"}
ADMIN_USERNAMES = {u.strip().lower() for u in os.environ.get("ADMIN_USERNAMES", "").split(",") if u.strip()}
SUPPORT_EMAIL = os.environ.get("SUPPORT_EMAIL", "").strip()
PAGES_DIR = BASE_DIR / "pages"

# Content filter for anything users write (listings, bios, messages).
# Mild car-talk words are allowed; slurs and strong profanity are refused.
profanity.load_censor_words(whitelist_words=["ass", "badass", "hell", "damn", "crap", "bitchin"])

def check_text(*values):
    for v in values:
        if v and profanity.contains_profanity(str(v)):
            raise HTTPException(status_code=400, detail="That contains language that isn't allowed on GearTrade. Please reword it.")

app = FastAPI(title="GearTrade API", version="2.0.0")

# CORS
# Set ALLOWED_ORIGINS in your environment as a comma-separated list, e.g.
#   ALLOWED_ORIGINS=https://geartrade.app,https://www.geartrade.app
# During local development the Expo dev server origin is allowed by default.
_default_origins = "http://localhost:8081,http://localhost:19006"
ALLOWED_ORIGINS = [
    o.strip() for o in os.environ.get("ALLOWED_ORIGINS", _default_origins).split(",") if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/uploads", StaticFiles(directory=str(UPLOAD_DIR)), name="uploads")

# ============== DATABASE ==============

def get_db():
    """Get database connection with RealDictCursor"""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL not set")
    return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)

def init_database():
    """Initialize database schema"""
    conn = get_db()
    cursor = conn.cursor()
    
    # Users table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            location TEXT,
            latitude FLOAT,
            longitude FLOAT,
            bio TEXT,
            profile_photo TEXT,
            account_type TEXT DEFAULT 'individual',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Sessions table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS sessions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            session_token TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Cars table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS cars (
            id SERIAL PRIMARY KEY,
            owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            make TEXT NOT NULL,
            model TEXT NOT NULL,
            year INTEGER NOT NULL,
            price INTEGER NOT NULL,
            mileage INTEGER DEFAULT 0,
            condition TEXT DEFAULT 'Good',
            listing_type TEXT DEFAULT 'both',
            description TEXT,
            emoji TEXT DEFAULT '🚗',
            view_count INTEGER DEFAULT 0,
            boost_expires_at TIMESTAMP,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Car photos table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS car_photos (
            id SERIAL PRIMARY KEY,
            car_id INTEGER REFERENCES cars(id) ON DELETE CASCADE,
            photo_path TEXT NOT NULL,
            is_primary BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Likes table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS likes (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            car_id INTEGER REFERENCES cars(id) ON DELETE CASCADE,
            intent VARCHAR(10) DEFAULT 'buy',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, car_id)
        )
    ''')
    
    # Dismissals table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS dismissals (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            car_id INTEGER REFERENCES cars(id) ON DELETE CASCADE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, car_id)
        )
    ''')
    
    # Matches table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS matches (
            id SERIAL PRIMARY KEY,
            user1_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            user2_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            car1_id INTEGER REFERENCES cars(id) ON DELETE CASCADE,
            car2_id INTEGER REFERENCES cars(id) ON DELETE CASCADE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user1_id, user2_id)
        )
    ''')
    
    # Messages table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS messages (
            id SERIAL PRIMARY KEY,
            sender_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            receiver_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            content TEXT NOT NULL,
            is_read BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Upgrades for databases created by older versions of the app
    # (replaces the old one-off migrate_*.py scripts)
    cursor.execute("ALTER TABLE likes ADD COLUMN IF NOT EXISTS intent VARCHAR(10) DEFAULT 'buy'")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS latitude FLOAT")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS longitude FLOAT")
    # Buyers can connect without a car of their own, so a match may have one car
    cursor.execute("ALTER TABLE matches ALTER COLUMN car1_id DROP NOT NULL")
    cursor.execute("ALTER TABLE matches ALTER COLUMN car2_id DROP NOT NULL")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_suspended BOOLEAN DEFAULT FALSE")
    cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS terms_accepted_at TIMESTAMP")
    # Moderation: blocks, reports, support requests
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS blocks (
            blocker_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            blocked_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (blocker_id, blocked_id)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reports (
            id SERIAL PRIMARY KEY,
            reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            reported_user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            target_type TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            details TEXT,
            status TEXT DEFAULT 'open',
            resolution TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS support_requests (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            email TEXT NOT NULL,
            message TEXT NOT NULL,
            handled BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(session_token)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_pair ON messages(sender_id, receiver_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_cars_owner ON cars(owner_id)")
    
    conn.commit()
    conn.close()

@app.on_event("startup")
async def startup():
    init_database()
    print("✅ Database initialized")

# ============== MODELS ==============

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
LISTING_TYPES = {"sale", "trade", "both"}
INTENTS = {"buy", "trade"}

class UserSignup(BaseModel):
    username: str
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)

    account_type: str = "individual"
    accept_terms: bool = False

    @field_validator("account_type")
    @classmethod
    def _acct_ok(cls, v):
        if v not in ("individual", "dealer"):
            raise ValueError("account_type must be individual or dealer")
        return v

    @field_validator("username")
    @classmethod
    def _username_ok(cls, v):
        if not USERNAME_RE.match(v):
            raise ValueError("Username must be 3-30 characters: letters, numbers, _ . -")
        return v
    location: Optional[str] = Field(None, max_length=100)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    bio: Optional[str] = Field(None, max_length=1000)

class UserLogin(BaseModel):
    username: str
    password: str

class UserUpdate(BaseModel):
    location: Optional[str] = Field(None, max_length=100)
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    bio: Optional[str] = Field(None, max_length=1000)

class CarCreate(BaseModel):
    make: str = Field(min_length=1, max_length=40)
    model: str = Field(min_length=1, max_length=60)
    year: int = Field(ge=1886, le=2100)
    price: int = Field(ge=0, le=100_000_000)
    mileage: int = Field(0, ge=0, le=5_000_000)
    condition: str = Field("Good", max_length=30)
    listing_type: str = "both"
    description: str = Field("", max_length=2000)
    emoji: str = Field("🚗", max_length=8)

    @field_validator("listing_type")
    @classmethod
    def _lt_ok(cls, v):
        if v not in LISTING_TYPES:
            raise ValueError("listing_type must be sale, trade or both")
        return v

class CarUpdate(BaseModel):
    make: Optional[str] = Field(None, min_length=1, max_length=40)
    model: Optional[str] = Field(None, min_length=1, max_length=60)
    year: Optional[int] = Field(None, ge=1886, le=2100)
    price: Optional[int] = Field(None, ge=0, le=100_000_000)
    mileage: Optional[int] = Field(None, ge=0, le=5_000_000)
    condition: Optional[str] = Field(None, max_length=30)
    listing_type: Optional[str] = None
    description: Optional[str] = Field(None, max_length=2000)
    emoji: Optional[str] = Field(None, max_length=8)

    @field_validator("listing_type")
    @classmethod
    def _lt_ok(cls, v):
        if v is not None and v not in LISTING_TYPES:
            raise ValueError("listing_type must be sale, trade or both")
        return v

class SwipeAction(BaseModel):
    car_id: int
    action: str
    intent: Optional[str] = 'buy'  # 'trade' or 'buy', defaults to 'buy'

    @field_validator("intent")
    @classmethod
    def _intent_ok(cls, v):
        v = v or "buy"
        if v not in INTENTS:
            raise ValueError("intent must be buy or trade")
        return v

class AccountDelete(BaseModel):
    password: str

class ReportCreate(BaseModel):
    target_type: str          # 'car', 'user' or 'message'
    target_id: int
    reason: str = Field(min_length=1, max_length=60)
    details: Optional[str] = Field(None, max_length=1000)

    @field_validator("target_type")
    @classmethod
    def _tt_ok(cls, v):
        if v not in ("car", "user", "message"):
            raise ValueError("target_type must be car, user or message")
        return v

class BlockCreate(BaseModel):
    user_id: int

class SupportCreate(BaseModel):
    email: EmailStr
    message: str = Field(min_length=5, max_length=3000)

class ReportResolve(BaseModel):
    action: str   # dismiss | remove_car | delete_message | suspend_user

class MessageSend(BaseModel):
    receiver_id: int
    content: str = Field(min_length=1, max_length=2000)

# ============== AUTH HELPERS ==============

def hash_password(password: str) -> str:
    """Hash password with bcrypt (secure, salted)"""
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")

def verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against a stored bcrypt hash.

    Falls back to legacy SHA256 for any accounts created before the
    bcrypt migration, so existing users can still log in. On a successful
    legacy login you should re-hash and update their stored hash.
    """
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        # Stored hash isn't bcrypt (legacy SHA256 account)
        legacy = hashlib.sha256(password.encode()).hexdigest()
        return secrets.compare_digest(legacy, password_hash)

def generate_token() -> str:
    """Generate secure session token"""
    return secrets.token_hex(32)

async def get_current_user(authorization: str = Header(None)) -> int:
    """Dependency to get current user from session token"""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    
    token = authorization.split(" ")[1]
    
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT s.user_id FROM sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.session_token = %s
        AND s.created_at + INTERVAL '7 days' > NOW()
        AND COALESCE(u.is_suspended, FALSE) = FALSE
    """, (token,))
    
    result = cursor.fetchone()
    db.close()
    
    if not result:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    
    return result['user_id']

def is_admin(cursor, user_id: int) -> bool:
    if not ADMIN_USERNAMES:
        return False
    cursor.execute("SELECT username FROM users WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    return bool(row) and row['username'].lower() in ADMIN_USERNAMES

async def require_admin(user_id: int = Depends(get_current_user)) -> int:
    db = get_db()
    ok = is_admin(db.cursor(), user_id)
    db.close()
    if not ok:
        raise HTTPException(status_code=403, detail="Admins only")
    return user_id

def is_blocked(cursor, a: int, b: int) -> bool:
    """True if either user has blocked the other."""
    cursor.execute("""
        SELECT 1 FROM blocks
        WHERE (blocker_id = %s AND blocked_id = %s) OR (blocker_id = %s AND blocked_id = %s)
    """, (a, b, b, a))
    return cursor.fetchone() is not None

# Hides a user's content from someone who blocked them / was blocked by them
NOT_BLOCKED_SQL = """NOT EXISTS (SELECT 1 FROM blocks b
    WHERE (b.blocker_id = %s AND b.blocked_id = {other}) OR (b.blocker_id = {other} AND b.blocked_id = %s))"""

# ============== UTILITIES ==============

def calculate_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance between two coordinates in miles (Haversine formula)"""
    R = 3959  # Earth radius in miles
    
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    
    a = sin(dlat/2)**2 + cos(lat1) * cos(lat2) * sin(dlon/2)**2
    c = 2 * atan2(sqrt(a), sqrt(1-a))
    
    return R * c

# ============== AUTH ENDPOINTS ==============

@app.get("/", include_in_schema=False)
async def home_page():
    return FileResponse(BASE_DIR / "geartrade.html")

@app.get("/dealer", include_in_schema=False)
async def dealer_page():
    return FileResponse(BASE_DIR / "dealer-dashboard.html")

@app.get("/api/health")
async def health():
    return {"status": "ok", "app": "GearTrade API", "version": "2.1.0"}

@app.post("/api/auth/signup")
async def signup(user: UserSignup):
    """Create new user account"""
    if not user.accept_terms:
        raise HTTPException(status_code=400, detail="Please agree to the Terms of Service to create an account.")
    check_text(user.username, user.bio, user.location)
    db = get_db()
    cursor = db.cursor()
    
    try:
        password_hash = hash_password(user.password)
        cursor.execute("""
            INSERT INTO users (username, email, password_hash, location, latitude, longitude, bio, account_type, terms_accepted_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW()) RETURNING id
        """, (user.username, user.email, password_hash, user.location, user.latitude, user.longitude, user.bio, user.account_type))
        
        user_id = cursor.fetchone()['id']
        
        # Create session
        session_token = generate_token()
        cursor.execute("""
            INSERT INTO sessions (user_id, session_token)
            VALUES (%s, %s)
        """, (user_id, session_token))
        
        db.commit()
        
        return {
            "success": True,
            "user_id": user_id,
            "username": user.username,
            "token": session_token
        }
    except psycopg2.IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="Username or email already exists")
    finally:
        db.close()

@app.post("/api/auth/login")
async def login(credentials: UserLogin):
    """Login and create session"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT id, username, password_hash, COALESCE(is_suspended, FALSE) AS is_suspended
        FROM users 
        WHERE username = %s
    """, (credentials.username,))
    
    user = cursor.fetchone()
    if user and user['is_suspended']:
        db.close()
        raise HTTPException(status_code=403, detail="This account has been suspended for breaking the Terms of Service. Contact support if you think this is a mistake.")
    
    if not user or not verify_password(credentials.password, user['password_hash']):
        db.close()
        raise HTTPException(status_code=401, detail="Invalid credentials")
    
    # Transparently upgrade legacy SHA256 hashes to bcrypt on successful login
    if not user['password_hash'].startswith("$2"):
        cursor.execute(
            "UPDATE users SET password_hash = %s WHERE id = %s",
            (hash_password(credentials.password), user['id'])
        )
    
    # Create new session
    session_token = generate_token()
    cursor.execute("""
        INSERT INTO sessions (user_id, session_token)
        VALUES (%s, %s)
    """, (user['id'], session_token))
    
    db.commit()
    db.close()
    
    return {
        "success": True,
        "user_id": user['id'],
        "username": user['username'],
        "token": session_token
    }

@app.post("/api/auth/logout")
async def logout(user_id: int = Depends(get_current_user)):
    """Logout and invalidate session"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
    db.commit()
    db.close()
    return {"success": True}

@app.get("/api/auth/me")
async def get_me(user_id: int = Depends(get_current_user)):
    """Get current user info"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT id, username, email, location, latitude, longitude, bio, profile_photo, account_type, created_at
        FROM users WHERE id = %s
    """, (user_id,))
    
    user = cursor.fetchone()
    admin = is_admin(cursor, user_id) if user else False
    db.close()
    
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    return {**dict(user), "is_admin": admin}

@app.put("/api/auth/me")
async def update_me(updates: UserUpdate, user_id: int = Depends(get_current_user)):
    """Update current user profile"""
    check_text(updates.bio, updates.location)
    db = get_db()
    cursor = db.cursor()
    
    fields = []
    values = []
    
    if updates.location is not None:
        fields.append("location = %s")
        values.append(updates.location)
    
    if updates.latitude is not None:
        fields.append("latitude = %s")
        values.append(updates.latitude)
    
    if updates.longitude is not None:
        fields.append("longitude = %s")
        values.append(updates.longitude)
    
    if updates.bio is not None:
        fields.append("bio = %s")
        values.append(updates.bio)
    
    if fields:
        values.append(user_id)
        cursor.execute(f"""
            UPDATE users SET {', '.join(fields)}
            WHERE id = %s
        """, values)
        db.commit()
    
    db.close()
    return {"success": True}

# ============== CAR ENDPOINTS ==============

@app.get("/api/cars/marketplace")
async def get_marketplace(
    user_id: int = Depends(get_current_user),
    max_distance: Optional[int] = None,
    include_rejected: bool = False
):
    """Get cars for swiping (sorted by boost, then distance)"""
    db = get_db()
    cursor = db.cursor()
    
    # Get current user location
    cursor.execute("SELECT latitude, longitude FROM users WHERE id = %s", (user_id,))
    user_location = cursor.fetchone()
    user_lat = user_location['latitude'] if user_location else None
    user_lng = user_location['longitude'] if user_location else None
    
    # Build exclusion clause
    exclusion_clause = ""
    if not include_rejected:
        exclusion_clause = "AND c.id NOT IN (SELECT car_id FROM dismissals WHERE user_id = %s)"
    
    not_blocked = NOT_BLOCKED_SQL.format(other="c.owner_id")
    # Get cars
    query = f"""
        SELECT 
            c.id, c.make, c.model, c.year, c.price, c.mileage,
            c.condition, c.listing_type, c.description, c.emoji, c.view_count,
            c.boost_expires_at,
            u.username as owner_username,
            u.location as owner_location,
            u.latitude as owner_latitude,
            u.longitude as owner_longitude,
            u.account_type as owner_account_type,
            u.id as owner_id
        FROM cars c
        JOIN users u ON c.owner_id = u.id
        WHERE c.is_active = TRUE
        AND c.owner_id != %s
        AND COALESCE(u.is_suspended, FALSE) = FALSE
        AND {not_blocked}
        AND c.id NOT IN (SELECT car_id FROM likes WHERE user_id = %s)
        {exclusion_clause}
        ORDER BY 
            CASE WHEN c.boost_expires_at > NOW() THEN 0 ELSE 1 END,
            c.created_at DESC
        LIMIT 100
    """
    
    params = (user_id, user_id, user_id, user_id, user_id) if not include_rejected else (user_id, user_id, user_id, user_id)
    cursor.execute(query, params)
    
    cars = [dict(row) for row in cursor.fetchall()]
    
    # Calculate distance, filter, attach photos
    filtered_cars = []
    for car in cars:
        # Distance calculation
        if user_lat and user_lng and car['owner_latitude'] and car['owner_longitude']:
            distance = calculate_distance(user_lat, user_lng, car['owner_latitude'], car['owner_longitude'])
            car['distance_miles'] = round(distance)
            
            if max_distance and distance > max_distance:
                continue
        else:
            car['distance_miles'] = None
        
        # Attach photos
        cursor.execute("""
            SELECT photo_path FROM car_photos 
            WHERE car_id = %s 
            ORDER BY is_primary DESC, id ASC
        """, (car['id'],))
        car['photos'] = [r['photo_path'] for r in cursor.fetchall()]
        
        # Add dealer badge flag
        car['is_dealer'] = car['owner_account_type'] == 'dealer'
        
        # Coordinates are only used here for distance; never sent to other users
        car.pop('owner_latitude', None)
        car.pop('owner_longitude', None)
        filtered_cars.append(car)
    
    # Sort by distance if available
    if user_lat and user_lng:
        filtered_cars.sort(key=lambda x: (
            0 if x.get('boost_expires_at') and x['boost_expires_at'] > datetime.now() else 1,
            x['distance_miles'] if x['distance_miles'] is not None else 999999
        ))
    
    db.close()
    
    return {"cars": filtered_cars[:20]}

@app.get("/api/cars/my-garage")
async def get_my_garage(user_id: int = Depends(get_current_user)):
    """Get current user's cars"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT 
            id, make, model, year, price, mileage, condition, 
            listing_type, description, emoji, view_count, boost_expires_at, created_at
        FROM cars
        WHERE owner_id = %s AND is_active = TRUE
        ORDER BY created_at DESC
    """, (user_id,))
    
    cars = [dict(row) for row in cursor.fetchall()]
    
    # Attach photos
    for car in cars:
        cursor.execute("""
            SELECT photo_path FROM car_photos 
            WHERE car_id = %s 
            ORDER BY is_primary DESC, id ASC
        """, (car['id'],))
        car['photos'] = [r['photo_path'] for r in cursor.fetchall()]
    
    db.close()
    return {"cars": cars}

@app.post("/api/cars")
async def create_car(car: CarCreate, user_id: int = Depends(get_current_user)):
    """Create new car listing"""
    check_text(car.make, car.model, car.condition, car.description)
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        INSERT INTO cars (owner_id, make, model, year, price, mileage, condition, listing_type, description, emoji)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
    """, (user_id, car.make, car.model, car.year, car.price, car.mileage, car.condition, car.listing_type, car.description, car.emoji))
    
    car_id = cursor.fetchone()['id']
    db.commit()
    db.close()
    
    return {"success": True, "car_id": car_id}

@app.put("/api/cars/{car_id}")
async def update_car(car_id: int, updates: CarUpdate, user_id: int = Depends(get_current_user)):
    """Update car listing"""
    check_text(updates.make, updates.model, updates.condition, updates.description)
    db = get_db()
    cursor = db.cursor()
    
    # Verify ownership
    cursor.execute("SELECT owner_id FROM cars WHERE id = %s", (car_id,))
    car = cursor.fetchone()
    
    if not car or car['owner_id'] != user_id:
        db.close()
        raise HTTPException(status_code=403, detail="Not authorized")
    
    # Build update query
    fields = []
    values = []
    
    for field, value in updates.dict(exclude_unset=True).items():
        fields.append(f"{field} = %s")
        values.append(value)
    
    if fields:
        values.append(car_id)
        cursor.execute(f"""
            UPDATE cars SET {', '.join(fields)}
            WHERE id = %s
        """, values)
        db.commit()
    
    db.close()
    return {"success": True}

@app.delete("/api/cars/{car_id}")
async def delete_car(car_id: int, user_id: int = Depends(get_current_user)):
    """Soft delete car listing"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("UPDATE cars SET is_active = FALSE WHERE id = %s AND owner_id = %s", (car_id, user_id))
    
    if cursor.rowcount == 0:
        db.close()
        raise HTTPException(status_code=403, detail="Not authorized or car not found")
    
    db.commit()
    db.close()
    
    return {"success": True}

@app.post("/api/cars/{car_id}/view")
async def increment_view(car_id: int, user_id: int = Depends(get_current_user)):
    """Increment view count"""
    db = get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE cars SET view_count = view_count + 1 WHERE id = %s", (car_id,))
    db.commit()
    db.close()
    return {"success": True}

@app.post("/api/cars/{car_id}/photo")
@app.post("/api/upload/car-photo/{car_id}")  # old path, kept for compatibility
async def upload_car_photo(
    car_id: int,
    file: UploadFile = File(...),
    is_primary: bool = Form(False),
    user_id: int = Depends(get_current_user)
):
    """Upload a car photo (multipart form: file, is_primary)"""
    file_ext = (file.filename or "").rsplit('.', 1)[-1].lower()
    if file_ext not in ALLOWED_PHOTO_EXTS:
        raise HTTPException(status_code=400, detail="Photo must be JPG, PNG, WEBP, GIF or HEIC")
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Photo is larger than 10 MB")
    
    db = get_db()
    cursor = db.cursor()
    
    # Verify ownership
    cursor.execute("SELECT owner_id FROM cars WHERE id = %s", (car_id,))
    car = cursor.fetchone()
    
    if not car or car['owner_id'] != user_id:
        db.close()
        raise HTTPException(status_code=403, detail="Not authorized")
    
    filename = f"car_{car_id}_{secrets.token_hex(8)}.{file_ext}"
    (UPLOAD_DIR / filename).write_bytes(content)
    
    # First photo of a car is always primary
    cursor.execute("SELECT COUNT(*) AS n FROM car_photos WHERE car_id = %s", (car_id,))
    if cursor.fetchone()['n'] == 0:
        is_primary = True
    if is_primary:
        cursor.execute("UPDATE car_photos SET is_primary = FALSE WHERE car_id = %s", (car_id,))
    
    cursor.execute("""
        INSERT INTO car_photos (car_id, photo_path, is_primary)
        VALUES (%s, %s, %s)
    """, (car_id, f"/uploads/{filename}", is_primary))
    
    db.commit()
    db.close()
    
    return {"success": True, "photo_path": f"/uploads/{filename}"}

# ============== SWIPE ENDPOINTS ==============

@app.post("/api/swipe")
async def swipe(swipe: SwipeAction, user_id: int = Depends(get_current_user)):
    """Handle a swipe.

    'like' + intent 'buy'   -> the buyer is connected with the seller right away
                               (a lead; buyers don't need a car of their own).
    'like' + intent 'trade' -> a match happens once the owner also likes one of
                               your cars (mutual interest).
    'nope'                  -> the car is hidden from your deck.
    """
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("SELECT owner_id FROM cars WHERE id = %s AND is_active = TRUE", (swipe.car_id,))
    car = cursor.fetchone()
    if not car:
        db.close()
        raise HTTPException(status_code=404, detail="Car not found")
    owner_id = car['owner_id']
    if owner_id == user_id:
        db.close()
        raise HTTPException(status_code=400, detail="You can't swipe on your own car")
    if is_blocked(cursor, user_id, owner_id):
        db.close()
        raise HTTPException(status_code=404, detail="Car not found")
    
    if swipe.action == 'like':
        cursor.execute("""
            INSERT INTO likes (user_id, car_id, intent)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_id, car_id) DO UPDATE SET intent = EXCLUDED.intent
        """, (user_id, swipe.car_id, swipe.intent))
        
        # Did the owner like any of my cars?
        cursor.execute("""
            SELECT l.car_id AS my_car_id
            FROM likes l
            JOIN cars c ON l.car_id = c.id
            WHERE l.user_id = %s AND c.owner_id = %s AND c.is_active = TRUE
            ORDER BY l.created_at DESC
            LIMIT 1
        """, (owner_id, user_id))
        my_liked = cursor.fetchone()
        
        if my_liked or swipe.intent == 'buy':
            my_car_id = my_liked['my_car_id'] if my_liked else None
            # car1 belongs to user1 (lower id), car2 to user2
            if user_id < owner_id:
                car1, car2 = my_car_id, swipe.car_id
            else:
                car1, car2 = swipe.car_id, my_car_id
            cursor.execute("""
                INSERT INTO matches (user1_id, user2_id, car1_id, car2_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user1_id, user2_id) DO NOTHING
                RETURNING id
            """, (min(user_id, owner_id), max(user_id, owner_id), car1, car2))
            is_new = cursor.fetchone() is not None
            db.commit()
            
            cursor.execute("SELECT username FROM users WHERE id = %s", (owner_id,))
            other_user = cursor.fetchone()
            db.close()
            
            return {
                "success": True,
                "match": True,
                "new_match": is_new,
                "matched_user": other_user['username'],
                "matched_user_id": owner_id
            }
    
    elif swipe.action == 'nope':
        cursor.execute("""
            INSERT INTO dismissals (user_id, car_id)
            VALUES (%s, %s)
            ON CONFLICT DO NOTHING
        """, (user_id, swipe.car_id))
    
    else:
        db.close()
        raise HTTPException(status_code=400, detail="action must be like or nope")
    
    db.commit()
    db.close()
    
    return {"success": True, "match": False}

# ============== MATCH ENDPOINTS ==============

@app.get("/api/matches")
async def get_matches(user_id: int = Depends(get_current_user)):
    """Get all matches for current user"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT
            base.matched_user_id,
            base.their_car_id,
            base.my_car_id,
            u.username AS matched_username,
            u.location AS matched_location,
            u.account_type,
            COALESCE(c.make || ' ' || c.model,
                     'Wants your ' || mc.make || ' ' || mc.model) AS their_car,
            COALESCE(c.emoji, mc.emoji) AS their_emoji,
            COALESCE(c.listing_type, mc.listing_type) AS their_listing_type,
            my_like.intent AS my_intent,
            their_like.intent AS their_intent,
            (SELECT COUNT(*) FROM messages
             WHERE sender_id = base.matched_user_id
               AND receiver_id = %s
               AND is_read = FALSE) AS unread_count,
            base.matched_at
        FROM (
            SELECT
                CASE WHEN m.user1_id = %s THEN m.user2_id ELSE m.user1_id END AS matched_user_id,
                CASE WHEN m.user1_id = %s THEN m.car2_id ELSE m.car1_id END AS their_car_id,
                CASE WHEN m.user1_id = %s THEN m.car1_id ELSE m.car2_id END AS my_car_id,
                m.created_at AS matched_at
            FROM matches m
            WHERE %s IN (m.user1_id, m.user2_id)
        ) AS base
        JOIN users u ON u.id = base.matched_user_id
            AND COALESCE(u.is_suspended, FALSE) = FALSE
            AND NOT EXISTS (SELECT 1 FROM blocks b
                WHERE (b.blocker_id = %s AND b.blocked_id = u.id) OR (b.blocker_id = u.id AND b.blocked_id = %s))
        LEFT JOIN cars c ON c.id = base.their_car_id
        LEFT JOIN cars mc ON mc.id = base.my_car_id
        LEFT JOIN likes my_like ON my_like.user_id = %s AND my_like.car_id = base.their_car_id
        LEFT JOIN likes their_like ON their_like.user_id = base.matched_user_id AND their_like.car_id = base.my_car_id
        ORDER BY base.matched_at DESC
    """, (user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id))
    
    matches = [dict(row) for row in cursor.fetchall()]
    
    # Add dealer badge flag
    for match in matches:
        match['is_dealer'] = match['account_type'] == 'dealer'
    
    db.close()
    
    return {"matches": matches}

# ============== MESSAGE ENDPOINTS ==============

@app.get("/api/messages/unread/count")
async def get_unread_count(user_id: int = Depends(get_current_user)):
    """Get total unread message count"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT COUNT(*) as count
        FROM messages
        WHERE receiver_id = %s AND is_read = FALSE
    """, (user_id,))
    
    result = cursor.fetchone()
    db.close()
    
    return {"unread_count": result['count']}

@app.get("/api/messages/{other_user_id}")
async def get_messages(other_user_id: int, user_id: int = Depends(get_current_user)):
    """Get message history with another user"""
    db = get_db()
    cursor = db.cursor()
    
    cursor.execute("""
        SELECT 
            id, sender_id, receiver_id, content, is_read, created_at
        FROM messages
        WHERE (sender_id = %s AND receiver_id = %s)
           OR (sender_id = %s AND receiver_id = %s)
        ORDER BY created_at ASC
    """, (user_id, other_user_id, other_user_id, user_id))
    
    messages = [dict(row) for row in cursor.fetchall()]
    db.close()
    
    return {"messages": messages}

@app.post("/api/messages")
async def send_message(message: MessageSend, user_id: int = Depends(get_current_user)):
    """Send a message"""
    db = get_db()
    cursor = db.cursor()
    
    # Verify they're matched
    cursor.execute("""
        SELECT id FROM matches
        WHERE (%s IN (user1_id, user2_id)) AND (%s IN (user1_id, user2_id))
    """, (user_id, message.receiver_id))
    
    if not cursor.fetchone():
        db.close()
        raise HTTPException(status_code=403, detail="Not matched with this user")
    if is_blocked(cursor, user_id, message.receiver_id):
        db.close()
        raise HTTPException(status_code=403, detail="You can't message this user")
    check_text(message.content)
    
    cursor.execute("""
        INSERT INTO messages (sender_id, receiver_id, content)
        VALUES (%s, %s, %s) RETURNING id
    """, (user_id, message.receiver_id, message.content))
    
    message_id = cursor.fetchone()['id']
    db.commit()
    db.close()
    
    return {"success": True, "message_id": message_id}

# ============== WEBSOCKET CHAT ==============

class ConnectionManager:
    def __init__(self):
        self.active_connections: dict[int, WebSocket] = {}
    
    async def connect(self, user_id: int, websocket: WebSocket):
        await websocket.accept()
        self.active_connections[user_id] = websocket
    
    def disconnect(self, user_id: int):
        if user_id in self.active_connections:
            del self.active_connections[user_id]
    
    async def send_message(self, user_id: int, message: dict):
        if user_id in self.active_connections:
            try:
                await self.active_connections[user_id].send_json(message)
            except:
                self.disconnect(user_id)

manager = ConnectionManager()

@app.websocket("/ws/chat/{token}")
async def websocket_chat(websocket: WebSocket, token: str):
    """WebSocket endpoint for real-time chat"""
    # Verify token
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT s.user_id FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.session_token = %s
        AND s.created_at + INTERVAL '7 days' > NOW()
        AND COALESCE(u.is_suspended, FALSE) = FALSE
    """, (token,))
    result = cursor.fetchone()
    db.close()
    
    if not result:
        await websocket.close(code=1008)
        return
    
    user_id = result['user_id']
    await manager.connect(user_id, websocket)
    
    try:
        while True:
            data = await websocket.receive_json()
            
            if data.get('type') == 'message':
                content = str(data.get('content', '')).strip()[:2000]
                receiver_id = data.get('receiver_id')
                if not content or not isinstance(receiver_id, int):
                    continue
                db = get_db()
                cursor = db.cursor()
                # Only matched users may message each other
                cursor.execute("""
                    SELECT id FROM matches
                    WHERE %s IN (user1_id, user2_id) AND %s IN (user1_id, user2_id)
                """, (user_id, receiver_id))
                if not cursor.fetchone() or is_blocked(cursor, user_id, receiver_id):
                    db.close()
                    await websocket.send_json({'type': 'error', 'detail': 'Not matched with this user'})
                    continue
                if profanity.contains_profanity(content):
                    db.close()
                    await websocket.send_json({'type': 'error', 'detail': "That contains language that isn't allowed on GearTrade. Please reword it."})
                    continue
                data = {**data, 'content': content}
                cursor.execute("""
                    INSERT INTO messages (sender_id, receiver_id, content)
                    VALUES (%s, %s, %s) RETURNING id, created_at
                """, (user_id, data['receiver_id'], data['content']))
                msg = cursor.fetchone()
                db.commit()
                db.close()
                
                # Send to receiver
                await manager.send_message(data['receiver_id'], {
                    'type': 'message',
                    'message_id': msg['id'],
                    'sender_id': user_id,
                    'content': data['content'],
                    'created_at': msg['created_at'].isoformat()
                })
                
                # Confirm to sender
                await websocket.send_json({
                    'type': 'sent',
                    'message_id': msg['id'],
                    'created_at': msg['created_at'].isoformat()
                })
            
            elif data.get('type') == 'typing':
                # Forward typing indicator
                await manager.send_message(data['receiver_id'], {
                    'type': 'typing',
                    'sender_id': user_id,
                    'is_typing': data.get('is_typing', True)
                })
            
            elif data.get('type') == 'mark_read':
                # Mark messages as read
                db = get_db()
                cursor = db.cursor()
                cursor.execute("""
                    UPDATE messages SET is_read = TRUE
                    WHERE sender_id = %s AND receiver_id = %s AND is_read = FALSE
                """, (data['sender_id'], user_id))
                db.commit()
                db.close()
    
    except WebSocketDisconnect:
        manager.disconnect(user_id)
    except Exception as e:
        print(f"WebSocket error: {e}")
        manager.disconnect(user_id)

# ============== STATS ENDPOINTS ==============

@app.get("/api/stats")
async def get_stats(user_id: int = Depends(get_current_user)):
    """Get user statistics"""
    db = get_db()
    cursor = db.cursor()
    
    # Total matches
    cursor.execute("""
        SELECT COUNT(*) as count FROM matches
        WHERE %s IN (user1_id, user2_id)
    """, (user_id,))
    matches_count = cursor.fetchone()['count']
    
    # Total likes given
    cursor.execute("SELECT COUNT(*) as count FROM likes WHERE user_id = %s", (user_id,))
    likes_given = cursor.fetchone()['count']
    
    # Total likes received
    cursor.execute("""
        SELECT COUNT(*) as count FROM likes l
        JOIN cars c ON l.car_id = c.id
        WHERE c.owner_id = %s
    """, (user_id,))
    likes_received = cursor.fetchone()['count']
    
    # Total cars
    cursor.execute("SELECT COUNT(*) as count FROM cars WHERE owner_id = %s AND is_active = TRUE", (user_id,))
    cars_count = cursor.fetchone()['count']
    
    # Total views
    cursor.execute("SELECT SUM(view_count) as total FROM cars WHERE owner_id = %s", (user_id,))
    total_views = cursor.fetchone()['total'] or 0
    
    db.close()
    
    return {
        "matches": matches_count,
        "likes_given": likes_given,
        "likes_received": likes_received,
        "cars": cars_count,
        "total_views": total_views
    }

# ============== PROFILE ENDPOINTS ==============

@app.get("/api/users/{username}")
async def get_user_profile(username: str, user_id: int = Depends(get_current_user)):
    """Get public profile for a user"""
    db = get_db()
    cursor = db.cursor()
    
    # Get user
    cursor.execute("""
        SELECT id, username, location, bio, account_type, created_at
        FROM users
        WHERE username = %s AND COALESCE(is_suspended, FALSE) = FALSE
    """, (username,))
    
    user = cursor.fetchone()
    
    if not user:
        db.close()
        raise HTTPException(status_code=404, detail="User not found")
    
    profile_user_id = user['id']
    
    # Get their cars
    cursor.execute("""
        SELECT 
            c.id, c.make, c.model, c.year, c.price, c.mileage,
            c.condition, c.listing_type, c.emoji, c.view_count
        FROM cars c
        WHERE c.owner_id = %s AND c.is_active = TRUE
        ORDER BY c.created_at DESC
    """, (profile_user_id,))
    
    cars = [dict(row) for row in cursor.fetchall()]
    
    # Attach photos
    for car in cars:
        cursor.execute("""
            SELECT photo_path FROM car_photos 
            WHERE car_id = %s 
            ORDER BY is_primary DESC, id ASC
        """, (car['id'],))
        car['photos'] = [r['photo_path'] for r in cursor.fetchall()]
    
    # Get stats
    cursor.execute("SELECT COUNT(*) as count FROM matches WHERE %s IN (user1_id, user2_id)", (profile_user_id,))
    matches_count = cursor.fetchone()['count']
    
    cursor.execute("SELECT COUNT(*) as count FROM cars WHERE owner_id = %s AND is_active = TRUE", (profile_user_id,))
    cars_count = cursor.fetchone()['count']
    
    cursor.execute("SELECT SUM(view_count) as total FROM cars WHERE owner_id = %s", (profile_user_id,))
    total_views = cursor.fetchone()['total'] or 0
    
    db.close()
    
    user_dict = dict(user)
    user_dict['is_dealer'] = user_dict['account_type'] == 'dealer'
    
    return {
        "user": user_dict,
        "cars": cars,
        "stats": {
            "matches": matches_count,
            "cars": cars_count,
            "total_views": total_views
        }
    }


# ============== ACCOUNT DELETION ==============

@app.delete("/api/auth/me")
async def delete_account(body: AccountDelete, user_id: int = Depends(get_current_user)):
    """Permanently delete the signed-in account and everything it owns.

    Required by the App Store (guideline 5.1.1(v)). Asks for the password so an
    unattended phone can't be used to wipe someone's account.
    """
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT password_hash FROM users WHERE id = %s", (user_id,))
    row = cursor.fetchone()
    if not row or not verify_password(body.password, row['password_hash']):
        db.close()
        raise HTTPException(status_code=401, detail="That password isn't right.")

    cursor.execute("SELECT id FROM cars WHERE owner_id = %s", (user_id,))
    car_ids = [r['id'] for r in cursor.fetchall()]
    photo_paths = []
    if car_ids:
        cursor.execute("SELECT photo_path FROM car_photos WHERE car_id = ANY(%s)", (car_ids,))
        photo_paths = [r['photo_path'] for r in cursor.fetchall()]

    # Explicit deletes (older databases may lack ON DELETE CASCADE)
    cursor.execute("DELETE FROM messages WHERE sender_id = %s OR receiver_id = %s", (user_id, user_id))
    cursor.execute("DELETE FROM matches WHERE user1_id = %s OR user2_id = %s", (user_id, user_id))
    if car_ids:
        cursor.execute("DELETE FROM matches WHERE car1_id = ANY(%s) OR car2_id = ANY(%s)", (car_ids, car_ids))
        cursor.execute("DELETE FROM likes WHERE car_id = ANY(%s)", (car_ids,))
        cursor.execute("DELETE FROM dismissals WHERE car_id = ANY(%s)", (car_ids,))
        cursor.execute("DELETE FROM car_photos WHERE car_id = ANY(%s)", (car_ids,))
    cursor.execute("DELETE FROM likes WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM dismissals WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM cars WHERE owner_id = %s", (user_id,))
    cursor.execute("DELETE FROM blocks WHERE blocker_id = %s OR blocked_id = %s", (user_id, user_id))
    cursor.execute("UPDATE reports SET reporter_id = NULL WHERE reporter_id = %s", (user_id,))
    cursor.execute("DELETE FROM reports WHERE reported_user_id = %s", (user_id,))
    cursor.execute("UPDATE support_requests SET user_id = NULL WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
    cursor.execute("DELETE FROM users WHERE id = %s", (user_id,))
    db.commit()
    db.close()

    for path in photo_paths:
        if path.startswith("/uploads/"):
            try:
                (UPLOAD_DIR / Path(path).name).unlink(missing_ok=True)
            except OSError:
                pass
    return {"success": True}

# ============== BLOCKING ==============

@app.post("/api/blocks")
async def block_user(body: BlockCreate, user_id: int = Depends(get_current_user)):
    """Block a user: hides each other's cars, deals and messages."""
    if body.user_id == user_id:
        raise HTTPException(status_code=400, detail="You can't block yourself")
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT id FROM users WHERE id = %s", (body.user_id,))
    if not cursor.fetchone():
        db.close()
        raise HTTPException(status_code=404, detail="User not found")
    cursor.execute("""
        INSERT INTO blocks (blocker_id, blocked_id) VALUES (%s, %s)
        ON CONFLICT DO NOTHING
    """, (user_id, body.user_id))
    db.commit()
    db.close()
    return {"success": True}

@app.delete("/api/blocks/{blocked_id}")
async def unblock_user(blocked_id: int, user_id: int = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM blocks WHERE blocker_id = %s AND blocked_id = %s", (user_id, blocked_id))
    db.commit()
    db.close()
    return {"success": True}

@app.get("/api/blocks")
async def list_blocks(user_id: int = Depends(get_current_user)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT u.id, u.username, b.created_at FROM blocks b
        JOIN users u ON u.id = b.blocked_id
        WHERE b.blocker_id = %s ORDER BY b.created_at DESC
    """, (user_id,))
    rows = [dict(r) for r in cursor.fetchall()]
    db.close()
    return {"blocked": rows}

# ============== REPORTS ==============

@app.post("/api/reports")
async def create_report(body: ReportCreate, user_id: int = Depends(get_current_user)):
    """Report a listing, a user or a message for review."""
    db = get_db()
    cursor = db.cursor()
    if body.target_type == "car":
        cursor.execute("SELECT owner_id AS uid FROM cars WHERE id = %s", (body.target_id,))
    elif body.target_type == "user":
        cursor.execute("SELECT id AS uid FROM users WHERE id = %s", (body.target_id,))
    else:
        # only messages you sent or received can be reported
        cursor.execute("""
            SELECT sender_id AS uid FROM messages
            WHERE id = %s AND (sender_id = %s OR receiver_id = %s)
        """, (body.target_id, user_id, user_id))
    row = cursor.fetchone()
    if not row:
        db.close()
        raise HTTPException(status_code=404, detail="Couldn't find what you're reporting")
    if row['uid'] == user_id:
        db.close()
        raise HTTPException(status_code=400, detail="You can't report your own content")
    cursor.execute("""
        INSERT INTO reports (reporter_id, reported_user_id, target_type, target_id, reason, details)
        VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
    """, (user_id, row['uid'], body.target_type, body.target_id, body.reason, body.details))
    report_id = cursor.fetchone()['id']
    db.commit()
    db.close()
    return {"success": True, "report_id": report_id}

# ============== SUPPORT ==============

@app.post("/api/support")
async def contact_support(body: SupportCreate, authorization: str = Header(None)):
    """Contact form on /support. Works signed in or out."""
    db = get_db()
    cursor = db.cursor()
    uid = None
    if authorization and authorization.startswith("Bearer "):
        cursor.execute("SELECT user_id FROM sessions WHERE session_token = %s", (authorization.split(" ")[1],))
        r = cursor.fetchone()
        uid = r['user_id'] if r else None
    cursor.execute("INSERT INTO support_requests (user_id, email, message) VALUES (%s, %s, %s)",
                   (uid, body.email, body.message))
    db.commit()
    db.close()
    return {"success": True}

@app.get("/api/support/info")
async def support_info():
    return {"email": SUPPORT_EMAIL or None}

# ============== ADMIN (moderation) ==============

@app.get("/api/admin/reports")
async def admin_reports(status: str = "open", admin_id: int = Depends(require_admin)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT r.*, rep.username AS reporter_username, ru.username AS reported_username,
               COALESCE(ru.is_suspended, FALSE) AS reported_suspended
        FROM reports r
        LEFT JOIN users rep ON rep.id = r.reporter_id
        LEFT JOIN users ru ON ru.id = r.reported_user_id
        WHERE r.status = %s
        ORDER BY r.created_at ASC
        LIMIT 200
    """, (status,))
    reports = [dict(x) for x in cursor.fetchall()]
    for r in reports:
        if r['target_type'] == 'car':
            cursor.execute("SELECT year, make, model, description, is_active FROM cars WHERE id = %s", (r['target_id'],))
            c = cursor.fetchone()
            r['content'] = (f"{c['year']} {c['make']} {c['model']}: {c['description'] or ''}" if c else "(listing deleted)")
            r['content_live'] = bool(c and c['is_active'])
        elif r['target_type'] == 'message':
            cursor.execute("SELECT content FROM messages WHERE id = %s", (r['target_id'],))
            m = cursor.fetchone()
            r['content'] = m['content'] if m else "(message deleted)"
            r['content_live'] = bool(m)
        else:
            cursor.execute("SELECT bio FROM users WHERE id = %s", (r['target_id'],))
            u = cursor.fetchone()
            r['content'] = (u['bio'] or "(no bio)") if u else "(account deleted)"
            r['content_live'] = bool(u)
    db.close()
    return {"reports": reports}

@app.post("/api/admin/reports/{report_id}/resolve")
async def admin_resolve(report_id: int, body: ReportResolve, admin_id: int = Depends(require_admin)):
    if body.action not in ("dismiss", "remove_car", "delete_message", "suspend_user"):
        raise HTTPException(status_code=400, detail="Unknown action")
    db = get_db()
    cursor = db.cursor()
    cursor.execute("SELECT * FROM reports WHERE id = %s", (report_id,))
    r = cursor.fetchone()
    if not r:
        db.close()
        raise HTTPException(status_code=404, detail="Report not found")
    if body.action == "remove_car" and r['target_type'] == 'car':
        cursor.execute("UPDATE cars SET is_active = FALSE WHERE id = %s", (r['target_id'],))
    elif body.action == "delete_message" and r['target_type'] == 'message':
        cursor.execute("DELETE FROM messages WHERE id = %s", (r['target_id'],))
    elif body.action == "suspend_user" and r['reported_user_id']:
        cursor.execute("UPDATE users SET is_suspended = TRUE WHERE id = %s", (r['reported_user_id'],))
        cursor.execute("DELETE FROM sessions WHERE user_id = %s", (r['reported_user_id'],))
    elif body.action != "dismiss":
        db.close()
        raise HTTPException(status_code=400, detail="That action doesn't fit this report")
    # one decision closes every open report about the same thing;
    # suspending someone closes every open report about that person
    if body.action == "suspend_user" and r['reported_user_id']:
        cursor.execute("""
            UPDATE reports SET status = 'actioned', resolution = 'suspend_user', resolved_at = NOW()
            WHERE status = 'open' AND reported_user_id = %s
        """, (r['reported_user_id'],))
    cursor.execute("""
        UPDATE reports SET status = %s, resolution = %s, resolved_at = NOW()
        WHERE status = 'open' AND target_type = %s AND target_id = %s
    """, ('dismissed' if body.action == 'dismiss' else 'actioned', body.action, r['target_type'], r['target_id']))
    db.commit()
    db.close()
    return {"success": True}

@app.get("/api/admin/support")
async def admin_support(admin_id: int = Depends(require_admin)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("""
        SELECT s.*, u.username FROM support_requests s LEFT JOIN users u ON u.id = s.user_id
        WHERE s.handled = FALSE ORDER BY s.created_at ASC LIMIT 200
    """)
    rows = [dict(x) for x in cursor.fetchall()]
    db.close()
    return {"requests": rows}

@app.post("/api/admin/support/{req_id}/handled")
async def admin_support_handled(req_id: int, admin_id: int = Depends(require_admin)):
    db = get_db()
    cursor = db.cursor()
    cursor.execute("UPDATE support_requests SET handled = TRUE WHERE id = %s", (req_id,))
    db.commit()
    db.close()
    return {"success": True}

# ============== POLICY & ADMIN PAGES ==============

for _route, _file in [("/privacy", "privacy.html"), ("/terms", "terms.html"),
                      ("/support", "support.html"), ("/admin", "admin.html")]:
    def _make(fname):
        async def _page():
            return FileResponse(PAGES_DIR / fname)
        return _page
    app.add_api_route(_route, _make(_file), methods=["GET"], include_in_schema=False)

# ============== RUN ==============

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
