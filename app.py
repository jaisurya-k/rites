from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from werkzeug.security import generate_password_hash, check_password_hash
import os
from functools import wraps
from werkzeug.utils import secure_filename
import google.generativeai as genai
from urllib.parse import urlparse
import atexit

import pypdf
import docx
import json
from datetime import datetime, timedelta
import logging
import re
import atexit
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import threading
from apscheduler.schedulers.background import BackgroundScheduler
import difflib
from collections import Counter

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')

# Configure Gemini API
GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY')
if GEMINI_API_KEY:
    genai.configure(api_key=GEMINI_API_KEY)
    model = genai.GenerativeModel('gemini-2.5-flash')
    logger.info("✓ Gemini AI configured successfully")
else:
    model = None
    logger.warning("⚠️ GEMINI_API_KEY not found - AI features will be limited")

# Email configuration - Enhanced with no-reply format
app.config['MAIL_DEFAULT_SENDER_NAME'] = 'AI Work Sync'
app.config['MAIL_DEFAULT_SENDER'] = 'noreply@aiworksync.com'
app.config['MAIL_USERNAME'] = os.environ.get('MAIL_USERNAME', '')
app.config['MAIL_PASSWORD'] = os.environ.get('MAIL_PASSWORD', '')
app.config['MAIL_SERVER'] = 'smtp.gmail.com'
app.config['MAIL_PORT'] = 587
app.config['MAIL_USE_TLS'] = True

# File upload configuration
UPLOAD_FOLDER = 'uploads'
ALLOWED_EXTENSIONS = {'pdf', 'docx', 'txt'}
MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE

# Create upload folder if it doesn't exist
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Initialize scheduler
scheduler = BackgroundScheduler()


# Template filter for newlines to HTML breaks
@app.template_filter('nl2br')
def nl2br_filter(text):
    """Convert newlines to HTML line breaks and handle markdown-style formatting"""
    if not text:
        return text

    text = re.sub(r'<br\s*/?>', '\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\*\*([^\*]+)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\*([^\*]+)\*', r'<em>\1</em>', text)
    text = text.replace('\n', '<br>')

    return text


app.jinja_env.filters['nl2br'] = nl2br_filter

# Database connection pool - Render specific
DATABASE_URL = os.environ.get('DATABASE_URL')

if DATABASE_URL:
    # Parse the database URL for Render PostgreSQL
    url = urlparse(DATABASE_URL)

    try:
        db_pool = psycopg2.pool.SimpleConnectionPool(
            1, 20,
            dbname=url.path[1:],
            user=url.username,
            password=url.password,
            host=url.hostname,
            port=url.port,
            sslmode='require'
        )
        logger.info("✓ Database connection pool created successfully (Render)")
    except Exception as e:
        logger.error(f"❌ Failed to create database pool: {e}")
        db_pool = None
else:
    # Fallback to local database for development
    try:
        db_pool = psycopg2.pool.SimpleConnectionPool(
            1, 20,
            dbname=os.environ.get('DB_NAME', 'ai'),
            user=os.environ.get('DB_USER', 'postgres'),
            password=os.environ.get('DB_PASSWORD', '@jk3'),
            host=os.environ.get('DB_HOST', 'localhost'),
            port=os.environ.get('DB_PORT', '5432')
        )
        logger.info("✓ Database connection pool created successfully (Local)")
    except Exception as e:
        logger.error(f"❌ Failed to create database pool: {e}")
        db_pool = None


def get_db_connection():
    """Get database connection from pool with error handling"""
    try:
        if db_pool:
            conn = db_pool.getconn()
            return conn
        else:
            logger.error("Database pool not initialized")
            return None
    except Exception as e:
        logger.error(f"Database connection error: {e}")
        return None


def release_db_connection(conn):
    """Release database connection back to pool"""
    try:
        if conn and db_pool:
            db_pool.putconn(conn)
    except Exception as e:
        logger.error(f"Error releasing connection: {e}")


def initialize_database():
    """Initialize database tables on startup if they don't exist"""
    conn = get_db_connection()
    if not conn:
        logger.error("Failed to get database connection for initialization")
        return False

    try:
        cur = conn.cursor()

        # Check if 'code' table exists (your main users table)
        cur.execute("""
            SELECT EXISTS (
                SELECT FROM information_schema.tables 
                WHERE table_schema = 'public' 
                AND table_name = 'code'
            );
        """)

        code_table_exists = cur.fetchone()[0]

        if not code_table_exists:
            logger.info("Initializing database tables...")

            # Create code table (users)
            cur.execute("""
                CREATE TABLE code (
                    id SERIAL PRIMARY KEY,
                    name VARCHAR(100) NOT NULL,
                    email VARCHAR(100) UNIQUE NOT NULL,
                    password VARCHAR(255) NOT NULL,
                    role VARCHAR(50) NOT NULL,
                    interests TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'code' table")

            # Create learning table
            cur.execute("""
                CREATE TABLE learning (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    course_title VARCHAR(200) NOT NULL,
                    platform VARCHAR(100),
                    description TEXT,
                    status VARCHAR(50) DEFAULT 'In Progress',
                    extracted_skills JSONB,
                    difficulty VARCHAR(50),
                    topics JSONB,
                    file_path TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'learning' table")

            # Create work table
            cur.execute("""
                CREATE TABLE work (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    project_title VARCHAR(200) NOT NULL,
                    project_type VARCHAR(100),
                    description TEXT,
                    technologies TEXT,
                    status VARCHAR(50) DEFAULT 'In Progress',
                    required_skills JSONB,
                    complexity VARCHAR(50),
                    technical_areas JSONB,
                    suggestions JSONB,
                    match_percentage INTEGER DEFAULT 0,
                    matching_skills JSONB,
                    missing_skills JSONB,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'work' table")

            # Create chat table
            cur.execute("""
                CREATE TABLE chat (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    user_message TEXT NOT NULL,
                    bot_response TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'chat' table")

            # Create teams table
            cur.execute("""
                CREATE TABLE teams (
                    id SERIAL PRIMARY KEY,
                    team_name VARCHAR(200) NOT NULL,
                    description TEXT,
                    goals TEXT,
                    creator_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'teams' table")

            # Create team_members table
            cur.execute("""
                CREATE TABLE team_members (
                    id SERIAL PRIMARY KEY,
                    team_id INTEGER REFERENCES teams(id) ON DELETE CASCADE,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    role VARCHAR(50) DEFAULT 'Member',
                    joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(team_id, user_id)
                );
            """)
            logger.info("✓ Created 'team_members' table")

            # Create team_projects table
            cur.execute("""
                CREATE TABLE team_projects (
                    id SERIAL PRIMARY KEY,
                    team_id INTEGER REFERENCES teams(id) ON DELETE CASCADE,
                    project_title VARCHAR(200) NOT NULL,
                    description TEXT,
                    technologies TEXT,
                    status VARCHAR(50) DEFAULT 'Planning',
                    required_skills JSONB,
                    complexity VARCHAR(50),
                    technical_areas JSONB,
                    created_by INTEGER REFERENCES code(id) ON DELETE SET NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'team_projects' table")

            # Create team_tasks table
            cur.execute("""
                CREATE TABLE team_tasks (
                    id SERIAL PRIMARY KEY,
                    project_id INTEGER REFERENCES team_projects(id) ON DELETE CASCADE,
                    task_title VARCHAR(200) NOT NULL,
                    description TEXT,
                    status VARCHAR(50) DEFAULT 'To-Do',
                    assigned_to INTEGER REFERENCES code(id) ON DELETE SET NULL,
                    required_skills JSONB,
                    priority VARCHAR(50) DEFAULT 'Medium',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'team_tasks' table")

            # Create team_chat table
            cur.execute("""
                CREATE TABLE team_chat (
                    id SERIAL PRIMARY KEY,
                    team_id INTEGER REFERENCES teams(id) ON DELETE CASCADE,
                    user_id INTEGER REFERENCES code(id) ON DELETE SET NULL,
                    message TEXT NOT NULL,
                    is_ai BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'team_chat' table")

            # Create alert table
            cur.execute("""
                CREATE TABLE alert (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    title VARCHAR(200) NOT NULL,
                    message TEXT NOT NULL,
                    notification_type VARCHAR(50) DEFAULT 'default',
                    priority VARCHAR(50) DEFAULT 'medium',
                    metadata JSONB,
                    is_read BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'alert' table")

            # Create alert_setting table
            cur.execute("""
                CREATE TABLE alert_setting (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE UNIQUE,
                    email_enabled BOOLEAN DEFAULT FALSE,
                    email_frequency VARCHAR(50) DEFAULT 'daily',
                    user_email VARCHAR(100),
                    learning_alerts BOOLEAN DEFAULT TRUE,
                    project_alerts BOOLEAN DEFAULT TRUE,
                    skill_alerts BOOLEAN DEFAULT TRUE,
                    team_alerts BOOLEAN DEFAULT TRUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'alert_setting' table")

            # Create calendar_events table
            cur.execute("""
                CREATE TABLE calendar_events (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER REFERENCES code(id) ON DELETE CASCADE,
                    event_date DATE NOT NULL,
                    event_title VARCHAR(200) NOT NULL,
                    event_type VARCHAR(50) DEFAULT 'learning',
                    description TEXT,
                    status VARCHAR(50) DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            logger.info("✓ Created 'calendar_events' table")

            # Create indexes for better performance
            cur.execute("CREATE INDEX idx_learning_user_id ON learning(user_id);")
            cur.execute("CREATE INDEX idx_work_user_id ON work(user_id);")
            cur.execute("CREATE INDEX idx_chat_user_id ON chat(user_id);")
            cur.execute("CREATE INDEX idx_alert_user_id ON alert(user_id);")
            cur.execute("CREATE INDEX idx_alert_is_read ON alert(is_read);")
            cur.execute("CREATE INDEX idx_team_members_user_id ON team_members(user_id);")
            cur.execute("CREATE INDEX idx_team_members_team_id ON team_members(team_id);")
            cur.execute("CREATE INDEX idx_team_projects_team_id ON team_projects(team_id);")
            cur.execute("CREATE INDEX idx_team_tasks_project_id ON team_tasks(project_id);")
            cur.execute("CREATE INDEX idx_team_chat_team_id ON team_chat(team_id);")
            cur.execute("CREATE INDEX idx_calendar_events_user_id ON calendar_events(user_id);")
            cur.execute("CREATE INDEX idx_calendar_events_date ON calendar_events(event_date);")

            logger.info("✓ Created all indexes")

            conn.commit()
            logger.info("✅ Database initialization complete!")
        else:
            logger.info("✅ Database tables already exist")

        cur.close()
        release_db_connection(conn)
        return True

    except Exception as e:
        conn.rollback()
        logger.error(f"❌ Database initialization error: {e}")
        if conn:
            release_db_connection(conn)
        return False


def login_required(f):
    """Decorator to require login for routes"""

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            flash("Please log in to access this page.", "warning")
            return redirect(url_for('login'))
        return f(*args, **kwargs)

    return decorated_function


def allowed_file(filename):
    """Check if file extension is allowed"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def extract_text_from_pdf(file_path):
    """Extract text from PDF file"""
    try:
        text = ""
        with open(file_path, 'rb') as file:
            # Using pypdf (secure replacement for PyPDF2)
            pdf_reader = pypdf.PdfReader(file)
            for page in pdf_reader.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"
        return text.strip()
    except Exception as e:
        logger.error(f"PDF extraction error: {e}")
        return None


def extract_text_from_docx(file_path):
    """Extract text from DOCX file"""
    try:
        doc = docx.Document(file_path)
        text = "\n".join([paragraph.text for paragraph in doc.paragraphs if paragraph.text])
        return text.strip()
    except Exception as e:
        logger.error(f"DOCX extraction error: {e}")
        return None


def extract_text_from_txt(file_path):
    """Extract text from TXT file"""
    try:
        with open(file_path, 'r', encoding='utf-8') as file:
            return file.read().strip()
    except Exception as e:
        logger.error(f"TXT extraction error: {e}")
        return None


def normalize_skill_name(skill):
    """Normalize skill names for better matching"""
    if not skill or not isinstance(skill, str):
        return ""

    # Convert to lowercase and strip
    skill = skill.lower().strip()

    # Remove common prefixes/suffixes and normalize variations
    replacements = {
        'programming': 'programming',
        'coding': 'programming',
        'development': 'development',
        'web dev': 'web development',
        'web development': 'web development',
        'data analysis': 'data analysis',
        'data analytics': 'data analysis',
        'machine learning': 'machine learning',
        'ml': 'machine learning',
        'ai': 'artificial intelligence',
        'artificial intelligence': 'artificial intelligence',
        'deep learning': 'deep learning',
        'natural language processing': 'natural language processing',
        'nlp': 'natural language processing',
        'computer vision': 'computer vision',
        'database': 'database',
        'sql': 'sql',
        'nosql': 'nosql',
        'frontend': 'frontend development',
        'front-end': 'frontend development',
        'backend': 'backend development',
        'back-end': 'backend development',
        'full stack': 'full stack development',
        'full-stack': 'full stack development',
        'ui/ux': 'ui/ux design',
        'ui ux': 'ui/ux design',
        'user interface': 'ui/ux design',
        'user experience': 'ui/ux design',
        'cloud computing': 'cloud computing',
        'aws': 'aws',
        'amazon web services': 'aws',
        'azure': 'azure',
        'google cloud': 'google cloud platform',
        'gcp': 'google cloud platform',
        'docker': 'docker',
        'kubernetes': 'kubernetes',
        'k8s': 'kubernetes',
        'ci/cd': 'ci/cd',
        'continuous integration': 'ci/cd',
        'continuous deployment': 'ci/cd',
        'devops': 'devops',
        'agile': 'agile methodology',
        'scrum': 'agile methodology',
        'project management': 'project management',
        'version control': 'version control',
        'git': 'git',
        'testing': 'software testing',
        'unit testing': 'software testing',
        'integration testing': 'software testing',
        'api': 'api development',
        'rest api': 'api development',
        'graphql': 'api development',
        'microservices': 'microservices',
        'serverless': 'serverless architecture',
        'mobile development': 'mobile development',
        'android': 'mobile development',
        'ios': 'mobile development',
        'react': 'react',
        'react.js': 'react',
        'angular': 'angular',
        'vue': 'vue.js',
        'vue.js': 'vue.js',
        'node.js': 'node.js',
        'nodejs': 'node.js',
        'express.js': 'express.js',
        'django': 'django',
        'flask': 'flask',
        'spring': 'spring framework',
        'spring boot': 'spring framework',
        'laravel': 'laravel',
        'ruby on rails': 'ruby on rails',
        'rails': 'ruby on rails',
        'php': 'php',
        'java': 'java',
        'python': 'python',
        'javascript': 'javascript',
        'typescript': 'typescript',
        'c++': 'c++',
        'c#': 'c#',
        'swift': 'swift',
        'kotlin': 'kotlin',
        'go': 'go',
        'rust': 'rust',
        'r': 'r',
        'matlab': 'matlab',
        'excel': 'excel',
        'tableau': 'tableau',
        'power bi': 'power bi',
        'data visualization': 'data visualization',
        'big data': 'big data',
        'hadoop': 'hadoop',
        'spark': 'spark',
        'kafka': 'kafka',
        'cybersecurity': 'cybersecurity',
        'network security': 'cybersecurity',
        'ethical hacking': 'cybersecurity',
        'blockchain': 'blockchain',
        'cryptocurrency': 'blockchain',
        'iot': 'internet of things',
        'internet of things': 'internet of things',
        'ar/vr': 'ar/vr',
        'augmented reality': 'ar/vr',
        'virtual reality': 'ar/vr',
        'game development': 'game development',
        'unity': 'game development',
        'unreal engine': 'game development'
    }

    # Check for exact matches in replacements
    if skill in replacements:
        return replacements[skill]

    # Check for partial matches
    for key, value in replacements.items():
        if key in skill or skill in key:
            return value

    # Remove common words and keep the core skill
    common_words = ['basic', 'advanced', 'intermediate', 'fundamental', 'fundamentals',
                    'introduction', 'introduction to', 'complete', 'comprehensive',
                    'master', 'mastering', 'learn', 'learning', 'course', 'tutorial',
                    'guide', 'essential', 'essentials', 'professional', 'expert']

    words = skill.split()
    filtered_words = [word for word in words if word not in common_words and len(word) > 2]

    if filtered_words:
        return ' '.join(filtered_words)

    return skill


def analyze_course_with_gemini(text_content, course_title, platform="", description=""):
    """Use Gemini AI to extract skills and generate summary"""
    if not model:
        return get_default_course_analysis(course_title)

    try:
        content_info = f"Course Title: {course_title}\n"
        if platform:
            content_info += f"Platform: {platform}\n"
        if description:
            content_info += f"Description: {description}\n"
        if text_content:
            content_info += f"\nCourse Content:\n{text_content[:4000]}"

        prompt = f"""Analyze the following course/learning material and provide a structured response in JSON format.

{content_info}

Please provide:
1. A list of key skills that will be learned (maximum 8 skills, be specific and practical)
2. A concise 2-3 sentence summary of what this course teaches
3. The estimated difficulty level (Beginner/Intermediate/Advanced)
4. Main topics covered (maximum 5 topics)

IMPORTANT: For skills, extract specific technical and professional skills that would be relevant for job roles and projects. Focus on actionable, measurable skills.

Respond ONLY with valid JSON in this exact format (no markdown, no backticks):
{{
    "skills": ["skill1", "skill2", "skill3"],
    "summary": "Course summary here",
    "difficulty": "Beginner/Intermediate/Advanced",
    "topics": ["topic1", "topic2", "topic3"]
}}"""

        response = model.generate_content(prompt)
        result_text = response.text.strip()
        result_text = result_text.replace('```json', '').replace('```', '').strip()
        analysis = json.loads(result_text)

        # Normalize skill names
        if isinstance(analysis.get('skills'), list):
            normalized_skills = []
            for skill in analysis['skills']:
                normalized = normalize_skill_name(skill)
                if normalized and normalized not in normalized_skills:
                    normalized_skills.append(normalized)
            analysis['skills'] = normalized_skills

        if not isinstance(analysis.get('skills'), list) or not analysis['skills']:
            analysis['skills'] = [normalize_skill_name(course_title), "problem solving", "practical application"]
        if not analysis.get('summary'):
            analysis['summary'] = f"Comprehensive course covering {course_title} concepts and practical applications"
        if not analysis.get('difficulty'):
            analysis['difficulty'] = "Intermediate"
        if not isinstance(analysis.get('topics'), list) or not analysis['topics']:
            analysis['topics'] = [course_title, "Core concepts"]

        return analysis

    except json.JSONDecodeError as e:
        logger.error(f"JSON parsing error: {e}")
        return get_default_course_analysis(course_title)
    except Exception as e:
        logger.error(f"Gemini API error: {e}")
        return get_default_course_analysis(course_title)


def get_default_course_analysis(course_title):
    """Return default course analysis"""
    return {
        "skills": [normalize_skill_name(course_title), "problem solving", "practical application"],
        "summary": f"Comprehensive course covering {course_title} concepts and practical applications",
        "difficulty": "Intermediate",
        "topics": [course_title, "Core concepts"]
    }


def analyze_project_with_gemini(project_title, project_type, description, technologies):
    """Use Gemini AI to analyze project and extract required skills"""
    if not model:
        return get_default_project_analysis(project_title, project_type)

    try:
        content_info = f"Project Title: {project_title}\n"
        content_info += f"Project Type: {project_type}\n"
        if description:
            content_info += f"Description: {description}\n"
        if technologies:
            content_info += f"Technologies Used: {technologies}\n"

        prompt = f"""Analyze the following project and provide a structured response in JSON format.

{content_info}

Please provide:
1. Required skills for this project (maximum 8 skills, be specific)
2. A 2-3 sentence analysis of what this project involves
3. Complexity level (Simple/Moderate/Complex)
4. Key technical areas (maximum 5 areas)
5. Improvement suggestions (maximum 4)

IMPORTANT: For required skills, extract specific technical and professional skills that would be needed to complete this project successfully.

Respond ONLY with valid JSON (no markdown, no backticks):
{{
    "required_skills": ["skill1", "skill2"],
    "analysis": "Project analysis",
    "complexity": "Simple/Moderate/Complex",
    "technical_areas": ["area1", "area2"],
    "suggestions": ["suggestion1", "suggestion2"]
}}"""

        response = model.generate_content(prompt)
        result_text = response.text.strip()
        result_text = result_text.replace('```json', '').replace('```', '').strip()
        analysis = json.loads(result_text)

        # Normalize skill names
        if isinstance(analysis.get('required_skills'), list):
            normalized_skills = []
            for skill in analysis['required_skills']:
                normalized = normalize_skill_name(skill)
                if normalized and normalized not in normalized_skills:
                    normalized_skills.append(normalized)
            analysis['required_skills'] = normalized_skills

        if not isinstance(analysis.get('required_skills'), list) or not analysis['required_skills']:
            analysis['required_skills'] = [normalize_skill_name(project_title), normalize_skill_name(project_type),
                                           "problem solving"]
        if not analysis.get('analysis'):
            analysis['analysis'] = f"Project focused on {project_title} using {project_type} technologies"
        if not analysis.get('complexity'):
            analysis['complexity'] = "Moderate"
        if not isinstance(analysis.get('technical_areas'), list) or not analysis['technical_areas']:
            analysis['technical_areas'] = [normalize_skill_name(project_type), "Software Development"]
        if not isinstance(analysis.get('suggestions'), list):
            analysis['suggestions'] = ["Add documentation", "Implement testing", "Consider scalability"]

        return analysis

    except json.JSONDecodeError as e:
        logger.error(f"JSON parsing error: {e}")
        return get_default_project_analysis(project_title, project_type)
    except Exception as e:
        logger.error(f"Project AI analysis error: {e}")
        return get_default_project_analysis(project_title, project_type)


def get_default_project_analysis(project_title, project_type):
    """Return default project analysis"""
    return {
        "required_skills": [normalize_skill_name(project_title), normalize_skill_name(project_type), "problem solving"],
        "analysis": f"Project working on {project_title} using {project_type} technologies",
        "complexity": "Moderate",
        "technical_areas": [normalize_skill_name(project_type), "Software Development"],
        "suggestions": ["Add documentation", "Implement testing", "Consider scalability"]
    }


def calculate_skill_similarity(skill1, skill2):
    """Calculate similarity between two skills using multiple methods"""
    skill1 = str(skill1).lower().strip()
    skill2 = str(skill2).lower().strip()

    # Exact match
    if skill1 == skill2:
        return 1.0

    # One skill contains the other
    if skill1 in skill2 or skill2 in skill1:
        return 0.9

    # Use sequence matcher for partial matches
    similarity = difflib.SequenceMatcher(None, skill1, skill2).ratio()

    # Check for common skill patterns
    common_patterns = [
        ('python', 'python programming'),
        ('javascript', 'js'),
        ('html', 'html5'),
        ('css', 'css3'),
        ('sql', 'database'),
        ('mongodb', 'database'),
        ('react', 'react.js'),
        ('node', 'node.js'),
        ('express', 'express.js'),
        ('aws', 'amazon web services'),
        ('gcp', 'google cloud platform'),
        ('ui', 'user interface'),
        ('ux', 'user experience'),
        ('ai', 'artificial intelligence'),
        ('ml', 'machine learning'),
        ('nlp', 'natural language processing')
    ]

    for pattern1, pattern2 in common_patterns:
        if (skill1 == pattern1 and skill2 == pattern2) or (skill1 == pattern2 and skill2 == pattern1):
            return 0.95

    return similarity


def calculate_skill_match(learning_skills, project_skills):
    """Calculate percentage match between learned and project skills using semantic matching"""
    if not learning_skills or not project_skills:
        return 0, [], []

    # Normalize all skills
    learning_skills = [normalize_skill_name(skill) for skill in learning_skills if skill and isinstance(skill, str)]
    project_skills = [normalize_skill_name(skill) for skill in project_skills if skill and isinstance(skill, str)]

    # Remove duplicates
    learning_skills = list(set(learning_skills))
    project_skills = list(set(project_skills))

    if not project_skills:
        return 0, [], []

    matching_skills = []
    missing_skills = []
    skill_scores = []

    # Calculate similarity for each project skill
    for project_skill in project_skills:
        best_match = None
        best_score = 0

        for learning_skill in learning_skills:
            similarity = calculate_skill_similarity(learning_skill, project_skill)
            if similarity > best_score:
                best_score = similarity
                best_match = learning_skill

        # Consider it a match if similarity is above threshold
        if best_score >= 0.7:  # Adjusted threshold for better matching
            matching_skills.append({
                'project_skill': project_skill,
                'learning_skill': best_match,
                'similarity': best_score
            })
            skill_scores.append(best_score)
        else:
            missing_skills.append(project_skill)

    # Calculate weighted match percentage
    if project_skills:
        if skill_scores:
            # Use weighted average based on similarity scores
            match_percentage = sum(skill_scores) / len(project_skills) * 100
        else:
            match_percentage = 0
    else:
        match_percentage = 0

    # Prepare simplified matching skills list for display
    simple_matches = [match['project_skill'] for match in matching_skills]

    logger.info(
        f"Skill match calculation: {len(simple_matches)} matches, {len(missing_skills)} missing, {match_percentage:.1f}% match")
    logger.info(f"Matching skills: {simple_matches}")
    logger.info(f"Missing skills: {missing_skills}")

    return int(match_percentage), simple_matches, missing_skills


def recalculate_all_project_matches(user_id):
    """Recalculate match percentages for all projects when new learning is added"""
    conn = get_db_connection()
    if not conn:
        logger.error("Cannot recalculate project matches: No database connection")
        return

    try:
        cur = conn.cursor()

        # Get ALL user skills from ALL courses
        cur.execute("""
            SELECT extracted_skills FROM learning 
            WHERE user_id = %s AND extracted_skills IS NOT NULL
        """, (user_id,))

        all_learning_skills = []
        for row in cur.fetchall():
            if row[0]:
                skills = safe_json_loads(row[0])
                all_learning_skills.extend(skills)

        # Remove duplicates and normalize
        all_learning_skills = list(set([normalize_skill_name(s) for s in all_learning_skills if s]))

        logger.info(f"Recalculating projects for user {user_id} with {len(all_learning_skills)} total skills")

        # Get all active projects
        cur.execute("""
            SELECT id, project_title, required_skills, match_percentage 
            FROM work WHERE user_id = %s AND status != 'Completed'
        """, (user_id,))

        projects = cur.fetchall()
        updated_count = 0

        for project_id, project_title, req_skills, current_match in projects:
            project_skills = safe_json_loads(req_skills)

            # Recalculate match
            new_match_percentage, matching_skills, missing_skills = calculate_skill_match(
                all_learning_skills, project_skills
            )

            # Update project if match percentage changed
            if new_match_percentage != current_match:
                cur.execute("""
                    UPDATE work 
                    SET match_percentage = %s, matching_skills = %s, missing_skills = %s, updated_at = NOW()
                    WHERE id = %s AND user_id = %s
                """, (
                    new_match_percentage, json.dumps(matching_skills), json.dumps(missing_skills), project_id, user_id))
                updated_count += 1

                logger.info(f"Updated project '{project_title}': {current_match}% → {new_match_percentage}%")

                # Create notification if match improved significantly
                if new_match_percentage > current_match + 20:  # Only notify for significant improvements
                    create_notification(
                        user_id,
                        f"Skill Match Improved!",
                        f"Your project '{project_title}' now has {new_match_percentage}% skill match (was {current_match}%)",
                        "skill_match",
                        "medium",
                        {"project_title": project_title, "old_match": current_match, "new_match": new_match_percentage}
                    )

        conn.commit()
        cur.close()
        release_db_connection(conn)

        logger.info(f"Recalculation complete: Updated {updated_count} out of {len(projects)} projects")

    except Exception as e:
        conn.rollback()
        logger.error(f"Error recalculating project matches: {e}")
        if conn:
            release_db_connection(conn)


def safe_json_loads(data, default=None):
    """Safely parse JSON data"""
    if data is None:
        return default if default is not None else []

    if isinstance(data, str):
        try:
            return json.loads(data)
        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"JSON decode error: {e}")
            return default if default is not None else []

    if isinstance(data, list):
        return data

    return default if default is not None else []


def clean_ai_response(text):
    """Clean AI response to remove HTML tags and format properly"""
    if not text:
        return text

    text = re.sub(r'<br\s*/?>', '\n', text)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = text.strip()

    return text


def assign_tasks_with_ai(team_members, tasks):
    """AI-powered task assignment based on member skills"""
    if not model:
        return {"assignments": [], "recommendations": ["Unable to generate AI assignments - API key not configured"]}

    try:
        members_info = "\n".join([
            f"- {m['name']}: Skills: {', '.join(m['skills'][:5])}"
            for m in team_members
        ])

        tasks_info = "\n".join([
            f"- Task {i + 1}: {t['title']} (Required: {', '.join(t['required_skills'][:3])})"
            for i, t in enumerate(tasks)
        ])

        prompt = f"""You are an AI task assignment system. Assign tasks to team members based on their skills.

Team Members:
{members_info}

Tasks to Assign:
{tasks_info}

Provide task assignments in JSON format:
{{
    "assignments": [
        {{"task_id": 0, "member_name": "Name", "reason": "Brief reason", "confidence": 85}}
    ],
    "recommendations": ["suggestion1", "suggestion2"]
}}

Respond ONLY with valid JSON."""

        response = model.generate_content(prompt)
        result_text = response.text.strip().replace('```json', '').replace('```', '').strip()
        return json.loads(result_text)

    except Exception as e:
        logger.error(f"AI task assignment error: {e}")
        return {"assignments": [], "recommendations": ["Unable to generate AI assignments"]}


# ==================== ENHANCED NOTIFICATION SYSTEM ====================

def get_notification_style(notification_type):
    """Get appropriate icon and color for notification type"""
    styles = {
        'learning': ('📚', '#4CAF50'),
        'project': ('💼', '#2196F3'),
        'skill_match': ('🎯', '#FF9800'),
        'skill_gap': ('⚠️', '#F44336'),
        'team': ('👥', '#9C27B0'),
        'daily_digest': ('📊', '#607D8B'),
        'default': ('🔔', '#667eea')
    }
    return styles.get(notification_type, styles['default'])


def create_professional_email_template(title, message, notification_type, icon, color):
    """Create professional email template with Naukri-style design"""
    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>AI Work Sync Notification</title>
        <style>
            /* Reset styles */
            * {{
                margin: 0;
                padding: 0;
                box-sizing: border-box;
            }}

            body {{
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
                line-height: 1.6;
                color: #333;
                background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
                margin: 0;
                padding: 20px;
            }}

            .email-container {{
                max-width: 600px;
                margin: 0 auto;
                background: #ffffff;
                border-radius: 12px;
                overflow: hidden;
                box-shadow: 0 10px 30px rgba(0, 0, 0, 0.1);
            }}

            .email-header {{
                background: linear-gradient(135deg, {color} 0%, {color}99 100%);
                padding: 30px;
                text-align: center;
                color: white;
            }}

            .header-icon {{
                font-size: 48px;
                margin-bottom: 15px;
                display: block;
            }}

            .header-title {{
                font-size: 24px;
                font-weight: 600;
                margin-bottom: 10px;
            }}

            .header-subtitle {{
                font-size: 14px;
                opacity: 0.9;
            }}

            .email-body {{
                padding: 40px 30px;
            }}

            .notification-card {{
                background: #f8f9fc;
                border-left: 4px solid {color};
                padding: 20px;
                border-radius: 8px;
                margin-bottom: 25px;
            }}

            .notification-title {{
                font-size: 18px;
                font-weight: 600;
                color: #2d3748;
                margin-bottom: 10px;
            }}

            .notification-message {{
                color: #4a5568;
                line-height: 1.6;
            }}

            .meta-info {{
                background: #f0f9ff;
                padding: 15px;
                border-radius: 8px;
                border: 1px solid #e2e8f0;
                margin-bottom: 25px;
            }}

            .meta-item {{
                display: flex;
                justify-content: space-between;
                padding: 5px 0;
                border-bottom: 1px solid #e2e8f0;
            }}

            .meta-item:last-child {{
                border-bottom: none;
            }}

            .meta-label {{
                font-weight: 600;
                color: #4a5568;
            }}

            .meta-value {{
                color: #2d3748;
            }}

            .cta-section {{
                text-align: center;
                margin: 30px 0;
            }}

            .cta-button {{
                display: inline-block;
                background: linear-gradient(135deg, {color} 0%, {color}dd 100%);
                color: white;
                padding: 12px 30px;
                text-decoration: none;
                border-radius: 25px;
                font-weight: 600;
                transition: all 0.3s ease;
            }}

            .cta-button:hover {{
                transform: translateY(-2px);
                box-shadow: 0 5px 15px rgba(0, 0, 0, 0.2);
            }}

            .email-footer {{
                background: #f7fafc;
                padding: 25px;
                text-align: center;
                border-top: 1px solid #e2e8f0;
                color: #718096;
            }}

            .footer-links {{
                margin: 15px 0;
            }}

            .footer-link {{
                color: {color};
                text-decoration: none;
                margin: 0 10px;
                font-size: 14px;
            }}

            .footer-disclaimer {{
                font-size: 12px;
                margin-top: 15px;
                line-height: 1.5;
                color: #a0aec0;
            }}

            .noreply-notice {{
                background: #fff3cd;
                border: 1px solid #ffeaa7;
                color: #856404;
                padding: 10px 15px;
                border-radius: 6px;
                margin: 20px 0;
                text-align: center;
                font-size: 12px;
            }}

            @media only screen and (max-width: 600px) {{
                .email-body {{
                    padding: 20px 15px;
                }}

                .email-header {{
                    padding: 20px;
                }}

                .header-title {{
                    font-size: 20px;
                }}
            }}
        </style>
    </head>
    <body>
        <div class="email-container">
            <!-- Header Section -->
            <div class="email-header">
                <span class="header-icon">{icon}</span>
                <h1 class="header-title">AI Work Sync</h1>
                <p class="header-subtitle">Smart Learning & Work Assistant</p>
            </div>

            <!-- Body Section -->
            <div class="email-body">
                <div class="notification-card">
                    <h2 class="notification-title">{title}</h2>
                    <p class="notification-message">{message}</p>
                </div>

                <!-- Meta Information -->
                <div class="meta-info">
                    <div class="meta-item">
                        <span class="meta-label">Notification Type:</span>
                        <span class="meta-value">{notification_type.replace('_', ' ').title()}</span>
                    </div>
                    <div class="meta-item">
                        <span class="meta-label">Sent:</span>
                        <span class="meta-value">{datetime.now().strftime('%Y-%m-%d %H:%M')}</span>
                    </div>
                    <div class="meta-item">
                        <span class="meta-label">Priority:</span>
                        <span class="meta-value">Important Update</span>
                    </div>
                </div>

                <!-- No-Reply Notice -->
                <div class="noreply-notice">
                    <strong>📧 Auto-generated Email:</strong> Please do not reply to this message. 
                    This email is sent from an unmonitored address.
                </div>

                <!-- Call to Action -->
                <div class="cta-section">
                    <a href="https://your-app.onrender.com/dashboard" class="cta-button">
                        View in Dashboard
                    </a>
                </div>
            </div>

            <!-- Footer Section -->
            <div class="email-footer">
                <div class="footer-links">
                    <a href="https://your-app.onrender.com/dashboard" class="footer-link">Dashboard</a>
                    <a href="https://your-app.onrender.com/notification_settings" class="footer-link">Notification Settings</a>
                    <a href="https://your-app.onrender.com/help" class="footer-link">Help Center</a>
                </div>

                <div class="footer-disclaimer">
                    <p>This is an automated notification from AI Work Sync.</p>
                    <p>If you believe you received this email in error or have any questions, 
                    please visit our <a href="https://your-app.onrender.com/help" style="color: {color};">Help Center</a>.</p>
                    <p>© 2024 AI Work Sync. All rights reserved.</p>
                </div>
            </div>
        </div>
    </body>
    </html>
    """


def send_notification_email(user_email, title, message, notification_type):
    """Send enhanced email notification with professional styling"""
    # Check if email is configured
    if not app.config['MAIL_USERNAME'] or not app.config['MAIL_PASSWORD']:
        logger.warning("Email not configured - skipping email notification")
        return

    try:
        # Email configuration
        smtp_server = app.config['MAIL_SERVER']
        port = app.config['MAIL_PORT']
        sender_email = app.config['MAIL_USERNAME']
        sender_name = app.config['MAIL_DEFAULT_SENDER_NAME']
        password = app.config['MAIL_PASSWORD']

        # Create message
        msg = MIMEMultipart('alternative')
        msg['From'] = f"{sender_name} <{sender_email}>"
        msg['To'] = user_email
        msg['Subject'] = f"🔔 {title}"
        msg['Reply-To'] = 'noreply@aiworksync.com'  # No-reply address

        # Get notification icon and color
        icon, color = get_notification_style(notification_type)

        # Professional HTML email template (Naukri-style)
        html = create_professional_email_template(title, message, notification_type, icon, color)

        # Plain text version for email clients that don't support HTML
        text = f"""
        AI Work Sync Notification
        {'=' * 50}

        {title}

        {message}

        Notification Type: {notification_type.replace('_', ' ').title()}

        This is an automated notification from AI Work Sync.
        Please do not reply to this email.

        Manage your preferences: https://your-app.onrender.com/notification_settings
        """

        # Attach both versions
        part1 = MIMEText(text, 'plain')
        part2 = MIMEText(html, 'html')

        msg.attach(part1)
        msg.attach(part2)

        # Send email
        server = smtplib.SMTP(smtp_server, port)
        server.starttls()
        server.login(sender_email, password)
        server.send_message(msg)
        server.quit()

        logger.info(f"✅ Professional email sent to {user_email}")

    except Exception as e:
        logger.error(f"❌ Error sending email to {user_email}: {str(e)}")


def create_notification(user_id, title, message, notification_type, priority='medium', metadata=None):
    """Create enhanced notification with professional formatting"""
    # Enhanced titles based on type
    enhanced_titles = {
        'learning': f"📚 Learning Update: {title}",
        'project': f"💼 Project Alert: {title}",
        'skill_match': f"🎯 Skill Match Found: {title}",
        'skill_gap': f"⚠️ Skill Gap Alert: {title}",
        'team': f"👥 Team Update: {title}"
    }

    enhanced_title = enhanced_titles.get(notification_type, f"🔔 {title}")

    conn = get_db_connection()
    if not conn:
        return None

    try:
        cur = conn.cursor()

        # Create notification
        cur.execute("""
            INSERT INTO alert (user_id, title, message, notification_type, priority, metadata, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            RETURNING id
        """, (
            user_id, enhanced_title, message, notification_type, priority, json.dumps(metadata) if metadata else None))

        notification_id = cur.fetchone()[0]

        # Check user preferences for email
        cur.execute("""
            SELECT email_enabled, email_frequency, user_email 
            FROM alert_setting WHERE user_id = %s
        """, (user_id,))

        pref_result = cur.fetchone()
        if pref_result and pref_result[0]:  # email_enabled
            email_frequency = pref_result[1]
            user_email = pref_result[2]

            if email_frequency == 'real-time' and user_email:
                # Send immediate email
                threading.Thread(
                    target=send_notification_email,
                    args=(user_email, enhanced_title, message, notification_type)
                ).start()

        conn.commit()
        cur.close()
        release_db_connection(conn)

        logger.info(f"Notification created for user {user_id}: {enhanced_title}")
        return notification_id

    except Exception as e:
        logger.error(f"Error creating notification: {e}")
        if conn:
            release_db_connection(conn)
        return None


def send_daily_digest():
    """Send enhanced daily digest emails"""
    conn = get_db_connection()
    if not conn:
        return

    try:
        cur = conn.cursor()

        # Get users with daily digest enabled
        cur.execute("""
            SELECT user_id, user_email FROM alert_setting 
            WHERE email_enabled = TRUE AND email_frequency = 'daily' AND user_email IS NOT NULL
        """)

        users = cur.fetchall()

        for user_id, user_email in users:
            # Get today's notifications
            cur.execute("""
                SELECT title, message, notification_type, created_at 
                FROM alert 
                WHERE user_id = %s AND created_at >= CURRENT_DATE 
                ORDER BY created_at DESC
            """, (user_id,))

            notifications = cur.fetchall()

            if notifications:
                # Create enhanced digest email
                subject = "📊 Your Daily Learning & Work Digest"

                # Build digest content
                digest_content = "<h2 style='color: #2d3748; margin-bottom: 20px;'>📊 Today's Summary</h2>"

                for i, (title, msg, n_type, created_at) in enumerate(notifications):
                    icon, color = get_notification_style(n_type)
                    digest_content += f"""
                    <div style="background: #f8f9fc; padding: 15px; margin: 10px 0; border-radius: 8px; border-left: 4px solid {color};">
                        <div style="display: flex; align-items: center; margin-bottom: 8px;">
                            <span style="font-size: 20px; margin-right: 10px;">{icon}</span>
                            <strong style="color: #2d3748;">{title}</strong>
                        </div>
                        <p style="color: #4a5568; margin: 5px 0;">{msg}</p>
                        <div style="display: flex; justify-content: space-between; color: #718096; font-size: 12px;">
                            <span>{n_type.replace('_', ' ').title()}</span>
                            <span>{created_at.strftime('%I:%M %p')}</span>
                        </div>
                    </div>
                    """

                # Send using the enhanced email function
                threading.Thread(
                    target=send_notification_email,
                    args=(user_email, subject, digest_content, 'daily_digest')
                ).start()

        cur.close()
        release_db_connection(conn)

    except Exception as e:
        logger.error(f"Error sending daily digest: {e}")
        if conn:
            release_db_connection(conn)


def check_skill_matches(user_id):
    """Check for skill matches between learning and projects"""
    conn = get_db_connection()
    if not conn:
        return

    try:
        cur = conn.cursor()

        # Get user's skills from learning
        cur.execute("""
            SELECT extracted_skills, course_title FROM learning 
            WHERE user_id = %s AND extracted_skills IS NOT NULL
        """, (user_id,))

        learning_skills = {}
        for row in cur.fetchall():
            skills = safe_json_loads(row[0])
            learning_skills[row[1]] = skills

        # Get active projects
        cur.execute("""
            SELECT id, project_title, required_skills, match_percentage 
            FROM work WHERE user_id = %s AND status != 'Completed'
        """, (user_id,))

        projects = cur.fetchall()

        for project_id, project_title, req_skills, current_match in projects:
            project_skills = safe_json_loads(req_skills)

            # Check for new skill matches
            for course_title, course_skills in learning_skills.items():
                match_percentage, matching_skills, missing_skills = calculate_skill_match(
                    course_skills, project_skills
                )

                # If there's a significant match that wasn't previously detected
                if match_percentage > 70 and len(matching_skills) > 0:
                    create_notification(
                        user_id,
                        f"Skill Match Found!",
                        f"Your course '{course_title}' provides skills that match your project '{project_title}'. Matching skills: {', '.join(matching_skills[:3])}",
                        "skill_match",
                        "high",
                        {"course_title": course_title, "project_title": project_title,
                         "matching_skills": matching_skills}
                    )

        cur.close()
        release_db_connection(conn)

    except Exception as e:
        logger.error(f"Error checking skill matches: {e}")
        if conn:
            release_db_connection(conn)


def check_skill_gaps(user_id):
    """Check for skill gaps in projects"""
    conn = get_db_connection()
    if not conn:
        return

    try:
        cur = conn.cursor()

        # Get all user skills
        cur.execute("""
            SELECT extracted_skills FROM learning 
            WHERE user_id = %s AND extracted_skills IS NOT NULL
        """, (user_id,))

        all_skills = set()
        for row in cur.fetchall():
            skills = safe_json_loads(row[0])
            all_skills.update([s.lower() for s in skills if s])

        # Get projects with missing skills
        cur.execute("""
            SELECT id, project_title, missing_skills, match_percentage 
            FROM work WHERE user_id = %s AND status != 'Completed'
        """, (user_id,))

        projects = cur.fetchall()

        for project_id, project_title, missing_skills_json, match_percentage in projects:
            missing_skills = safe_json_loads(missing_skills_json)

            if missing_skills and match_percentage < 60:
                create_notification(
                    user_id,
                    f"Skill Gap Detected",
                    f"Your project '{project_title}' requires skills you haven't learned yet: {', '.join(missing_skills[:3])}",
                    "skill_gap",
                    "medium",
                    {"project_title": project_title, "missing_skills": missing_skills}
                )

        cur.close()
        release_db_connection(conn)

    except Exception as e:
        logger.error(f"Error checking skill gaps: {e}")
        if conn:
            release_db_connection(conn)


def check_skill_matches_for_all_users():
    """Check skill matches for all users"""
    conn = get_db_connection()
    if not conn:
        return

    try:
        cur = conn.cursor()
        cur.execute("SELECT id FROM code")
        users = cur.fetchall()

        for user_id, in users:
            check_skill_matches(user_id)
            check_skill_gaps(user_id)

        cur.close()
        release_db_connection(conn)

    except Exception as e:
        logger.error(f"Error checking skill matches for all users: {e}")
        if conn:
            release_db_connection(conn)


# Initialize scheduler only if not in testing mode
if not os.environ.get('TESTING'):
    try:
        scheduler.start()

        # Schedule daily tasks
        scheduler.add_job(
            func=send_daily_digest,
            trigger='cron',
            hour=9,
            minute=0,
            id='daily_digest'
        )

        scheduler.add_job(
            func=lambda: check_skill_matches_for_all_users(),
            trigger='cron',
            hour=8,
            minute=0,
            id='daily_skill_check'
        )

        logger.info("✓ Scheduler started successfully")
    except Exception as e:
        logger.error(f"❌ Failed to start scheduler: {e}")


# ==================== ROUTES ====================

@app.route('/')
def home():
    return render_template('home.html')


@app.route('/favicon.ico')
def favicon():
    return '', 204


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        role = request.form.get('role', '')
        interests = request.form.get('interests', '').strip()

        if not all([name, email, password, role]):
            flash("All fields are required.", "danger")
            return redirect(url_for('register'))

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "danger")
            return redirect(url_for('register'))

        if role not in ['Student', 'Employee']:
            flash("Invalid role selected.", "danger")
            return redirect(url_for('register'))

        conn = get_db_connection()
        if not conn:
            flash("Database connection error. Please try again.", "danger")
            return redirect(url_for('register'))

        try:
            cur = conn.cursor()
            cur.execute("SELECT id FROM code WHERE email = %s", (email,))
            existing_user = cur.fetchone()

            if existing_user:
                flash("Email already registered. Please login.", "warning")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('login'))

            hashed_password = generate_password_hash(password, method='pbkdf2:sha256')
            cur.execute(
                """INSERT INTO code (name, email, password, role, interests, created_at) 
                   VALUES (%s, %s, %s, %s, %s, NOW()) RETURNING id""",
                (name, email, hashed_password, role, interests)
            )
            user_id = cur.fetchone()[0]

            # Create default notification settings
            cur.execute("""
                INSERT INTO alert_setting (user_id, user_email, created_at)
                VALUES (%s, %s, NOW())
            """, (user_id, email))

            conn.commit()
            logger.info(f"New user registered: {email} (ID: {user_id})")
            cur.close()
            release_db_connection(conn)
            flash("Registration successful! Please log in.", "success")
            return redirect(url_for('login'))

        except Exception as e:
            conn.rollback()
            logger.error(f"Registration error: {e}")
            flash("Registration failed. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('register'))

    return render_template('register.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')

        if not email or not password:
            flash("Please enter both email and password.", "danger")
            return redirect(url_for('login'))

        conn = get_db_connection()
        if not conn:
            flash("Database connection error. Please try again.", "danger")
            return redirect(url_for('login'))

        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, name, password, role, interests FROM code WHERE email = %s",
                (email,)
            )
            user = cur.fetchone()
            cur.close()
            release_db_connection(conn)

            if user and check_password_hash(user[2], password):
                session['user_id'] = user[0]
                session['user_name'] = user[1]
                session['user_role'] = user[3]
                session['user_interests'] = user[4] if user[4] else ''
                logger.info(f"User logged in: {email}")
                flash(f"Welcome back, {user[1]}!", "success")
                return redirect(url_for('dashboard'))
            else:
                flash("Invalid email or password.", "danger")
                return redirect(url_for('login'))

        except Exception as e:
            logger.error(f"Login error: {e}")
            flash("Login failed. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('login'))

    return render_template('login.html')


@app.route('/dashboard')
@login_required
def dashboard():
    user_id = session.get('user_id')
    name = session.get('user_name', 'User')
    role = session.get('user_role', 'N/A')
    interests = session.get('user_interests', '')

    conn = get_db_connection()
    courses_count = 0
    skills_count = 0
    projects_count = 0
    teams_count = 0
    unread_notifications = 0

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM learning WHERE user_id = %s", (user_id,))
            result = cur.fetchone()
            courses_count = result[0] if result else 0

            cur.execute(
                "SELECT extracted_skills FROM learning WHERE user_id = %s AND extracted_skills IS NOT NULL",
                (user_id,)
            )
            all_skills = set()
            for row in cur.fetchall():
                if row[0]:
                    skills = safe_json_loads(row[0])
                    all_skills.update([s.lower().strip() for s in skills if s])
            skills_count = len(all_skills)

            cur.execute("SELECT COUNT(*) FROM work WHERE user_id = %s", (user_id,))
            result = cur.fetchone()
            projects_count = result[0] if result else 0

            cur.execute("SELECT COUNT(*) FROM team_members WHERE user_id = %s", (user_id,))
            result = cur.fetchone()
            teams_count = result[0] if result else 0

            # Get unread notifications count
            cur.execute("SELECT COUNT(*) FROM alert WHERE user_id = %s AND is_read = FALSE", (user_id,))
            result = cur.fetchone()
            unread_notifications = result[0] if result else 0

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Dashboard stats error: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('dashboard.html',
                           name=name,
                           role=role,
                           interests=interests,
                           courses_count=courses_count,
                           projects_count=projects_count,
                           skills_count=skills_count,
                           teams_count=teams_count,
                           unread_notifications=unread_notifications)


@app.route('/help')
@login_required
def help_center():
    """Help center page"""
    return render_template('help_center.html')


@app.route('/notifications')
@login_required
def notifications():
    """Notifications page"""
    user_id = session.get('user_id')
    conn = get_db_connection()
    notifications_list = []

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, title, message, notification_type, priority, is_read, created_at
                FROM alert 
                WHERE user_id = %s 
                ORDER BY created_at DESC
                LIMIT 50
            """, (user_id,))

            for row in cur.fetchall():
                notifications_list.append({
                    'id': row[0],
                    'title': row[1],
                    'message': row[2],
                    'notification_type': row[3],
                    'priority': row[4],
                    'is_read': row[5],
                    'created_at': row[6].strftime('%Y-%m-%d %H:%M') if row[6] else ''
                })

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error loading notifications: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('notifications.html', notifications=notifications_list)


@app.route('/notifications/<int:notification_id>/read', methods=['POST'])
@login_required
def mark_notification_read(notification_id):
    """Mark a notification as read"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE alert SET is_read = TRUE 
                WHERE id = %s AND user_id = %s
            """, (notification_id, user_id))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': True})
        except Exception as e:
            logger.error(f"Error marking notification as read: {e}")
            if conn:
                release_db_connection(conn)
            return jsonify({'success': False}), 500

    return jsonify({'success': False}), 500


@app.route('/notifications/mark_all_read', methods=['POST'])
@login_required
def mark_all_notifications_read():
    """Mark all notifications as read"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                UPDATE alert SET is_read = TRUE 
                WHERE user_id = %s AND is_read = FALSE
            """, (user_id,))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': True})
        except Exception as e:
            logger.error(f"Error marking all notifications as read: {e}")
            if conn:
                release_db_connection(conn)
            return jsonify({'success': False}), 500

    return jsonify({'success': False}), 500


@app.route('/notifications/<int:notification_id>/delete', methods=['POST'])
@login_required
def delete_notification(notification_id):
    """Delete a notification"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM alert WHERE id = %s AND user_id = %s", (notification_id, user_id))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': True})
        except Exception as e:
            logger.error(f"Error deleting notification: {e}")
            if conn:
                release_db_connection(conn)
            return jsonify({'success': False}), 500

    return jsonify({'success': False}), 500


@app.route('/update_email', methods=['POST'])
@login_required
def update_email():
    """Update user's email address"""
    user_id = session.get('user_id')
    new_email = request.form.get('new_email', '').strip().lower()
    password = request.form.get('password', '')

    if not new_email or not password:
        return jsonify({'success': False, 'message': 'Email and password are required'}), 400

    # Basic email validation
    import re
    email_pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    if not re.match(email_pattern, new_email):
        return jsonify({'success': False, 'message': 'Invalid email format'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'success': False, 'message': 'Database connection error'}), 500

    try:
        cur = conn.cursor()

        # Verify password
        cur.execute("SELECT password FROM code WHERE id = %s", (user_id,))
        user = cur.fetchone()

        if not user or not check_password_hash(user[0], password):
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': False, 'message': 'Incorrect password'}), 401

        # Check if email already exists
        cur.execute("SELECT id FROM code WHERE email = %s AND id != %s", (new_email, user_id))
        if cur.fetchone():
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': False, 'message': 'Email already in use'}), 400

        # Update email in code table
        cur.execute("UPDATE code SET email = %s WHERE id = %s", (new_email, user_id))

        # Update email in alert_setting table
        cur.execute("UPDATE alert_setting SET user_email = %s WHERE user_id = %s", (new_email, user_id))

        conn.commit()
        cur.close()
        release_db_connection(conn)

        # Create notification about email change
        create_notification(
            user_id,
            "Email Address Updated",
            f"Your email address has been successfully updated to {new_email}",
            "default",
            "high",
            {"new_email": new_email}
        )

        logger.info(f"User {user_id} updated email to {new_email}")
        return jsonify({'success': True, 'message': 'Email updated successfully', 'new_email': new_email}), 200

    except Exception as e:
        conn.rollback()
        logger.error(f"Error updating email: {e}")
        if conn:
            release_db_connection(conn)
        return jsonify({'success': False, 'message': 'Error updating email'}), 500


@app.route('/notification_settings', methods=['GET', 'POST'])
@login_required
def notification_settings():
    """Notification settings page"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if request.method == 'POST':
        # Update notification settings
        email_enabled = request.form.get('email_enabled') == 'true'
        email_frequency = request.form.get('email_frequency', 'daily')
        learning_alerts = request.form.get('learning_alerts') == 'true'
        project_alerts = request.form.get('project_alerts') == 'true'
        skill_alerts = request.form.get('skill_alerts') == 'true'
        team_alerts = request.form.get('team_alerts') == 'true'

        if conn:
            try:
                cur = conn.cursor()

                # Get user's current registered email
                cur.execute("SELECT email FROM code WHERE id = %s", (user_id,))
                row = cur.fetchone()
                registered_email = row[0] if row else ''

                cur.execute("""
                    INSERT INTO alert_setting 
                    (user_id, email_enabled, email_frequency, user_email, learning_alerts, 
                     project_alerts, skill_alerts, team_alerts, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (user_id) 
                    DO UPDATE SET 
                        email_enabled = EXCLUDED.email_enabled,
                        email_frequency = EXCLUDED.email_frequency,
                        user_email = EXCLUDED.user_email,
                        learning_alerts = EXCLUDED.learning_alerts,
                        project_alerts = EXCLUDED.project_alerts,
                        skill_alerts = EXCLUDED.skill_alerts,
                        team_alerts = EXCLUDED.team_alerts,
                        updated_at = NOW()
                """, (user_id, email_enabled, email_frequency, registered_email,
                      learning_alerts, project_alerts, skill_alerts, team_alerts))

                conn.commit()
                cur.close()
                release_db_connection(conn)
                flash("✅ Notification settings updated successfully!", "success")
            except Exception as e:
                logger.error(f"Error updating notification settings: {e}")
                flash("❌ Error updating settings. Please try again.", "danger")
                if conn:
                    release_db_connection(conn)
        return redirect(url_for('notification_settings'))

    # GET request - load current settings
    settings = {
        'email_enabled': False,
        'email_frequency': 'daily',
        'user_email': '',
        'learning_alerts': True,
        'project_alerts': True,
        'skill_alerts': True,
        'team_alerts': True
    }

    user_email = ''

    if conn:
        try:
            cur = conn.cursor()

            # Get user's registered email from code table
            cur.execute("SELECT email FROM code WHERE id = %s", (user_id,))
            row = cur.fetchone()
            user_email = row[0] if row else ''

            # Get notification settings
            cur.execute("SELECT * FROM alert_setting WHERE user_id = %s", (user_id,))
            row = cur.fetchone()

            if row:
                settings = {
                    'email_enabled': row[2],
                    'email_frequency': row[3],
                    'user_email': user_email,
                    'learning_alerts': row[4],
                    'project_alerts': row[5],
                    'skill_alerts': row[6],
                    'team_alerts': row[7]
                }
            else:
                settings['user_email'] = user_email

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error loading notification settings: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('notification_settings.html',
                           settings=settings,
                           user_email=user_email)


@app.route('/learning_tracker', methods=['GET', 'POST'])
@login_required
def learning_tracker():
    if request.method == 'POST':
        user_id = session.get('user_id')
        course_title = request.form.get('course_title', '').strip()
        platform = request.form.get('platform', '').strip()
        description = request.form.get('description', '').strip()
        status = request.form.get('status', 'In Progress')

        if not course_title:
            flash("Course title is required.", "danger")
            return redirect(url_for('learning_tracker'))

        extracted_skills = []
        ai_summary = description
        difficulty = "Intermediate"
        topics = []
        file_path = None
        text_content = None

        file = request.files.get('course_file')
        if file and file.filename and allowed_file(file.filename):
            try:
                filename = secure_filename(file.filename)
                timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
                filename = f"{user_id}_{timestamp}_{filename}"
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                file.save(file_path)

                file_ext = filename.rsplit('.', 1)[1].lower()

                if file_ext == 'pdf':
                    text_content = extract_text_from_pdf(file_path)
                elif file_ext == 'docx':
                    text_content = extract_text_from_docx(file_path)
                elif file_ext == 'txt':
                    text_content = extract_text_from_txt(file_path)

                if text_content:
                    logger.info(f"Extracted {len(text_content)} characters from {filename}")
            except Exception as e:
                logger.error(f"File upload error: {e}")
                flash("File upload failed, but continuing with analysis.", "warning")

        try:
            analysis = analyze_course_with_gemini(
                text_content if text_content else "",
                course_title,
                platform,
                description
            )
            extracted_skills = analysis.get('skills', [])
            ai_summary = analysis.get('summary', description)
            difficulty = analysis.get('difficulty', 'Intermediate')
            topics = analysis.get('topics', [])
            flash("✨ AI analyzed your course successfully!", "success")
        except Exception as e:
            logger.error(f"AI analysis error: {e}")
            extracted_skills = [normalize_skill_name(course_title)]
            ai_summary = description if description else f"Course on {course_title}"
            flash("Course added (AI analysis unavailable).", "info")

        conn = get_db_connection()
        if not conn:
            flash("Database connection error.", "danger")
            return redirect(url_for('learning_tracker'))

        try:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO learning 
                (user_id, course_title, platform, description, status, extracted_skills, 
                difficulty, topics, file_path, created_at) 
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())""",
                (user_id, course_title, platform, ai_summary, status,
                 json.dumps(extracted_skills), difficulty, json.dumps(topics), file_path)
            )
            conn.commit()
            logger.info(f"Course added for user {user_id}: {course_title}")

            # Create notification for new learning
            create_notification(
                user_id,
                f"New Learning Added: {course_title}",
                f"You added '{course_title}' to your learning tracker. AI identified {len(extracted_skills)} key skills.",
                "learning",
                "medium",
                {"course_title": course_title, "skills_count": len(extracted_skills)}
            )

            # Recalculate ALL project matches with the new learning
            threading.Thread(target=recalculate_all_project_matches, args=(user_id,)).start()

            cur.close()
            release_db_connection(conn)
            return redirect(url_for('course_view'))

        except Exception as e:
            conn.rollback()
            logger.error(f"Error saving course: {e}")
            flash("Error saving course. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('learning_tracker'))

    return render_template('learning_tracker.html')


@app.route('/course_view')
@login_required
def course_view():
    user_id = session.get('user_id')
    conn = get_db_connection()
    courses = []

    if conn:
        try:
            cur = conn.cursor()
            cur.execute(
                """SELECT id, course_title, platform, description, status, 
                extracted_skills, difficulty, topics, created_at 
                FROM learning WHERE user_id = %s ORDER BY created_at DESC""",
                (user_id,)
            )
            rows = cur.fetchall()

            for row in rows:
                courses.append({
                    'id': row[0],
                    'title': row[1],
                    'platform': row[2],
                    'description': row[3],
                    'status': row[4],
                    'skills': safe_json_loads(row[5]),
                    'difficulty': row[6],
                    'topics': safe_json_loads(row[7]),
                    'created_at': row[8].strftime('%Y-%m-%d') if row[8] else ''
                })

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error fetching courses: {e}")
            flash("Error loading courses.", "danger")
            if conn:
                release_db_connection(conn)

    return render_template('course_view.html', courses=courses)


@app.route('/project_tracker', methods=['GET', 'POST'])
@login_required
def project_tracker():
    if request.method == 'POST':
        user_id = session.get('user_id')
        project_title = request.form.get('project_title', '').strip()
        project_type = request.form.get('project_type', '').strip()
        description = request.form.get('description', '').strip()
        technologies = request.form.get('technologies', '').strip()
        status = request.form.get('status', 'In Progress')

        if not project_title or not project_type or not description:
            flash("Project title, type, and description are required.", "danger")
            return redirect(url_for('project_tracker'))

        try:
            analysis = analyze_project_with_gemini(
                project_title,
                project_type,
                description,
                technologies
            )

            required_skills = analysis.get('required_skills', [])
            ai_analysis = analysis.get('analysis', description)
            complexity = analysis.get('complexity', 'Moderate')
            technical_areas = analysis.get('technical_areas', [])
            suggestions = analysis.get('suggestions', [])
            flash("✨ AI analyzed your project successfully!", "success")

        except Exception as e:
            logger.error(f"Project analysis error: {e}")
            required_skills = [normalize_skill_name(project_title), normalize_skill_name(project_type)]
            ai_analysis = description
            complexity = "Moderate"
            technical_areas = [normalize_skill_name(project_type)]
            suggestions = ["Add documentation"]
            flash("Project added (AI analysis unavailable).", "info")

        conn = get_db_connection()
        if not conn:
            flash("Database connection error.", "danger")
            return redirect(url_for('project_tracker'))

        try:
            cur = conn.cursor()

            # Get ALL user skills from ALL courses (not just one)
            cur.execute("""
                SELECT extracted_skills FROM learning 
                WHERE user_id = %s AND extracted_skills IS NOT NULL
            """, (user_id,))

            all_learning_skills = []
            for row in cur.fetchall():
                if row[0]:
                    skills = safe_json_loads(row[0])
                    all_learning_skills.extend(skills)

            # Remove duplicates and normalize
            all_learning_skills = list(set([normalize_skill_name(s) for s in all_learning_skills if s]))

            logger.info(f"User {user_id} has {len(all_learning_skills)} unique skills from learning")
            logger.info(f"Project requires {len(required_skills)} skills: {required_skills}")

            match_percentage, matching_skills, missing_skills = calculate_skill_match(
                all_learning_skills, required_skills
            )

            logger.info(
                f"Match calculation: {match_percentage}% match, {len(matching_skills)} matching, {len(missing_skills)} missing")

            cur.execute(
                """INSERT INTO work 
                (user_id, project_title, project_type, description, technologies, status,
                required_skills, complexity, technical_areas, suggestions, match_percentage,
                matching_skills, missing_skills, created_at) 
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                RETURNING id""",
                (user_id, project_title, project_type, ai_analysis, technologies, status,
                 json.dumps(required_skills), complexity, json.dumps(technical_areas),
                 json.dumps(suggestions), match_percentage, json.dumps(matching_skills),
                 json.dumps(missing_skills))
            )

            project_id = cur.fetchone()[0]
            conn.commit()
            logger.info(f"Project added for user {user_id}: {project_title} (Match: {match_percentage}%)")

            # Create notification for new project
            create_notification(
                user_id,
                f"New Project Added: {project_title}",
                f"You started tracking '{project_title}'. Skill match: {match_percentage}% with your current learning.",
                "project",
                "medium",
                {"project_title": project_title, "match_percentage": match_percentage}
            )

            # Check for skill gaps
            if match_percentage < 60:
                create_notification(
                    user_id,
                    f"Skill Gap Detected in {project_title}",
                    f"Your project requires skills you haven't learned yet. Consider focusing on: {', '.join(missing_skills[:3])}",
                    "skill_gap",
                    "high",
                    {"project_title": project_title, "missing_skills": missing_skills}
                )

            cur.close()
            release_db_connection(conn)
            return redirect(url_for('project_view'))

        except Exception as e:
            conn.rollback()
            logger.error(f"Error saving project: {e}")
            flash("Error saving project. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('project_tracker'))

    return render_template('project_tracker.html')


@app.route('/project_view')
@login_required
def project_view():
    user_id = session.get('user_id')
    conn = get_db_connection()
    projects = []

    if conn:
        try:
            cur = conn.cursor()
            cur.execute(
                """SELECT id, project_title, project_type, description, technologies, status,
                required_skills, complexity, technical_areas, suggestions, match_percentage,
                matching_skills, missing_skills, created_at 
                FROM work WHERE user_id = %s ORDER BY created_at DESC""",
                (user_id,)
            )
            rows = cur.fetchall()

            for row in rows:
                projects.append({
                    'id': row[0],
                    'title': row[1] or '',
                    'type': row[2] or '',
                    'description': row[3] or '',
                    'technologies': row[4] or '',
                    'status': row[5] or 'In Progress',
                    'required_skills': safe_json_loads(row[6]),
                    'complexity': row[7] or 'Moderate',
                    'technical_areas': safe_json_loads(row[8]),
                    'suggestions': safe_json_loads(row[9]),
                    'match_percentage': row[10] if row[10] is not None else 0,
                    'matching_skills': safe_json_loads(row[11]),
                    'missing_skills': safe_json_loads(row[12]),
                    'created_at': row[13].strftime('%Y-%m-%d') if row[13] else ''
                })

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error fetching projects: {e}")
            flash("Error loading projects.", "danger")
            if conn:
                release_db_connection(conn)

    return render_template('project_view.html', projects=projects)


@app.route('/recalculate_project_matches')
@login_required
def recalculate_project_matches():
    """Manual endpoint to recalculate all project matches"""
    user_id = session.get('user_id')

    # Run recalculation in background
    threading.Thread(target=recalculate_all_project_matches, args=(user_id,)).start()

    flash("🔄 Project skill matches are being recalculated. This may take a few moments.", "info")
    return redirect(url_for('project_view'))


@app.route('/ai_mentor', methods=['GET', 'POST'])
@login_required
def ai_mentor():
    """AI-powered learning and work mentor chatbot"""
    user_id = session.get('user_id')
    user_name = session.get('user_name', 'User')

    if request.method == 'POST':
        user_message = request.form.get('message', '').strip()

        if not user_message:
            return redirect(url_for('ai_mentor'))

        conn = get_db_connection()
        if not conn:
            flash("Database connection error.", "danger")
            return redirect(url_for('ai_mentor'))

        try:
            cur = conn.cursor()

            cur.execute(
                """SELECT course_title, extracted_skills, status, difficulty, topics 
                FROM learning WHERE user_id = %s ORDER BY created_at DESC LIMIT 10""",
                (user_id,)
            )
            learning_data = cur.fetchall()

            cur.execute(
                """SELECT project_title, project_type, required_skills, complexity, 
                missing_skills, match_percentage FROM work WHERE user_id = %s 
                ORDER BY created_at DESC LIMIT 10""",
                (user_id,)
            )
            project_data = cur.fetchall()

            cur.execute(
                """SELECT user_message, bot_response FROM chat 
                WHERE user_id = %s ORDER BY created_at DESC LIMIT 5""",
                (user_id,)
            )
            chat_history = cur.fetchall()

            context = f"User: {user_name}\n\n"

            if learning_data:
                context += "Recent Learning:\n"
                for course in learning_data[:3]:
                    skills = safe_json_loads(course[1])
                    topics = safe_json_loads(course[4])
                    context += f"- {course[0]} ({course[2]}, {course[3]}) - Skills: {', '.join(skills[:3])}\n"

            if project_data:
                context += "\nCurrent Projects:\n"
                for project in project_data[:3]:
                    missing = safe_json_loads(project[4])
                    context += f"- {project[0]} ({project[1]}, {project[3]}) - Match: {project[5]}%"
                    if missing:
                        context += f", Missing: {', '.join(missing[:2])}"
                    context += "\n"

            if chat_history:
                context += "\nRecent Conversation:\n"
                for idx, chat in enumerate(reversed(chat_history)):
                    if idx < 3:
                        context += f"User: {chat[0][:100]}\n"
                        context += f"Assistant: {chat[1][:100]}\n"

            prompt = f"""You are an AI Learning & Work Mentor. You provide friendly, conversational advice.

**Context about the user:**
{context}

**User's Question:**
{user_message}

**Instructions:**
- Be warm, friendly, and conversational like ChatGPT
- Use natural language, not bullet points or HTML formatting
- Write in paragraphs, not lists
- Use emojis occasionally (1-2 per response) to be friendly
- Keep responses 2-4 short paragraphs
- Connect learning to their actual projects when relevant
- Give specific, actionable advice
- Be encouraging and supportive

**DO NOT use:**
- HTML tags like <br>, <strong>, etc.
- Bullet points or numbered lists
- Markdown formatting like **bold** or *italic*
- Formal or robotic language

**Instead, write naturally like you're talking to a friend.**

Now respond to the user's question in this natural, conversational style:"""

            if model:
                response = model.generate_content(prompt)
                bot_response = response.text.strip()
                bot_response = clean_ai_response(bot_response)
            else:
                bot_response = "I'm here to help! Since AI features are not fully configured, I'll provide general advice. Feel free to ask me about your learning progress or project planning."

            cur.execute(
                """INSERT INTO chat (user_id, user_message, bot_response, created_at) 
                VALUES (%s, %s, %s, NOW())""",
                (user_id, user_message, bot_response)
            )
            conn.commit()

            cur.close()
            release_db_connection(conn)

            return redirect(url_for('ai_mentor'))

        except Exception as e:
            conn.rollback()
            logger.error(f"AI Mentor error: {e}")
            flash("Error communicating with AI Mentor. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('ai_mentor'))

    conn = get_db_connection()
    chat_messages = []

    if conn:
        try:
            cur = conn.cursor()
            cur.execute(
                """SELECT user_message, bot_response, created_at 
                FROM chat WHERE user_id = %s ORDER BY created_at ASC""",
                (user_id,)
            )
            rows = cur.fetchall()

            for row in rows:
                chat_messages.append({
                    'user_message': row[0],
                    'bot_response': row[1],
                    'timestamp': row[2].strftime('%I:%M %p') if row[2] else ''
                })

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error loading chat history: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('ai_mentor.html',
                           chat_messages=chat_messages,
                           user_name=user_name)


@app.route('/collaborative_workspace')
@login_required
def collaborative_workspace():
    """Main collaborative workspace page"""
    user_id = session.get('user_id')
    conn = get_db_connection()
    my_teams = []
    available_teams = []

    if conn:
        try:
            cur = conn.cursor()

            # Get teams user is part of
            cur.execute("""
                SELECT t.id, t.team_name, t.description, t.created_at,
                       c.name as creator_name,
                       (SELECT COUNT(*) FROM team_members WHERE team_id = t.id) as member_count
                FROM teams t
                JOIN code c ON t.creator_id = c.id
                JOIN team_members tm ON tm.team_id = t.id
                WHERE tm.user_id = %s
                ORDER BY t.created_at DESC
            """, (user_id,))

            for row in cur.fetchall():
                my_teams.append({
                    'id': row[0],
                    'name': row[1],
                    'description': row[2],
                    'created_at': row[3].strftime('%Y-%m-%d') if row[3] else '',
                    'creator': row[4],
                    'member_count': row[5]
                })

            # Get available teams (public teams user is not part of)
            cur.execute("""
                SELECT t.id, t.team_name, t.description, t.created_at,
                       c.name as creator_name,
                       (SELECT COUNT(*) FROM team_members WHERE team_id = t.id) as member_count
                FROM teams t
                JOIN code c ON t.creator_id = c.id
                WHERE t.id NOT IN (
                    SELECT team_id FROM team_members WHERE user_id = %s
                )
                ORDER BY t.created_at DESC
                LIMIT 10
            """, (user_id,))

            for row in cur.fetchall():
                available_teams.append({
                    'id': row[0],
                    'name': row[1],
                    'description': row[2],
                    'created_at': row[3].strftime('%Y-%m-%d') if row[3] else '',
                    'creator': row[4],
                    'member_count': row[5]
                })

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error loading workspace: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('collaborative_workspace.html',
                           my_teams=my_teams,
                           available_teams=available_teams)


@app.route('/create_team', methods=['GET', 'POST'])
@login_required
def create_team():
    """Create a new team"""
    if request.method == 'POST':
        user_id = session.get('user_id')
        team_name = request.form.get('team_name', '').strip()
        description = request.form.get('description', '').strip()
        goals = request.form.get('goals', '').strip()

        if not team_name:
            flash("Team name is required.", "danger")
            return redirect(url_for('create_team'))

        conn = get_db_connection()
        if not conn:
            flash("Database connection error.", "danger")
            return redirect(url_for('create_team'))

        try:
            cur = conn.cursor()

            # Create team
            cur.execute("""
                INSERT INTO teams (team_name, description, goals, creator_id, created_at)
                VALUES (%s, %s, %s, %s, NOW())
                RETURNING id
            """, (team_name, description, goals, user_id))

            team_id = cur.fetchone()[0]

            # Add creator as team member
            cur.execute("""
                INSERT INTO team_members (team_id, user_id, role, joined_at)
                VALUES (%s, %s, 'Admin', NOW())
            """, (team_id, user_id))

            conn.commit()
            cur.close()
            release_db_connection(conn)

            # Create notification
            create_notification(
                user_id,
                f"Team Created: {team_name}",
                f"You successfully created the team '{team_name}'. Start inviting members and adding projects!",
                "team",
                "medium",
                {"team_name": team_name, "team_id": team_id}
            )

            flash(f"✨ Team '{team_name}' created successfully!", "success")
            return redirect(url_for('team_dashboard', team_id=team_id))

        except Exception as e:
            conn.rollback()
            logger.error(f"Error creating team: {e}")
            flash("Error creating team. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('create_team'))

    return render_template('create_team.html')


@app.route('/join_team/<int:team_id>')
@login_required
def join_team(team_id):
    """Join an existing team"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()

            # Check if already a member
            cur.execute("SELECT id FROM team_members WHERE team_id = %s AND user_id = %s",
                        (team_id, user_id))
            if cur.fetchone():
                flash("You are already a member of this team.", "info")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('collaborative_workspace'))

            # Add user to team
            cur.execute("""
                INSERT INTO team_members (team_id, user_id, role, joined_at)
                VALUES (%s, %s, 'Member', NOW())
            """, (team_id, user_id))

            # Get team name for notification
            cur.execute("SELECT team_name FROM teams WHERE id = %s", (team_id,))
            team_name = cur.fetchone()[0]

            conn.commit()
            cur.close()
            release_db_connection(conn)

            # Create notification
            create_notification(
                user_id,
                f"Joined Team: {team_name}",
                f"You successfully joined the team '{team_name}'. Start collaborating with your team members!",
                "team",
                "medium",
                {"team_name": team_name, "team_id": team_id}
            )

            flash("✨ Successfully joined the team!", "success")
            return redirect(url_for('team_dashboard', team_id=team_id))

        except Exception as e:
            conn.rollback()
            logger.error(f"Error joining team: {e}")
            flash("Error joining team.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('collaborative_workspace'))


@app.route('/team_dashboard/<int:team_id>')
@login_required
def team_dashboard(team_id):
    """Team dashboard with analytics and overview"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    team_info = None
    members = []
    projects = []
    team_skills = []
    skill_gaps = []

    if conn:
        try:
            cur = conn.cursor()

            # Check if user is team member
            cur.execute("SELECT role FROM team_members WHERE team_id = %s AND user_id = %s",
                        (team_id, user_id))
            member_check = cur.fetchone()

            if not member_check:
                flash("You are not a member of this team.", "danger")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('collaborative_workspace'))

            user_role = member_check[0]

            # Get team info
            cur.execute("""
                SELECT t.team_name, t.description, t.goals, t.created_at,
                       c.name as creator_name
                FROM teams t
                JOIN code c ON t.creator_id = c.id
                WHERE t.id = %s
            """, (team_id,))

            row = cur.fetchone()
            if row:
                team_info = {
                    'id': team_id,
                    'name': row[0],
                    'description': row[1],
                    'goals': row[2],
                    'created_at': row[3].strftime('%Y-%m-%d') if row[3] else '',
                    'creator': row[4],
                    'user_role': user_role
                }

            # Get team members with their skills
            cur.execute("""
                SELECT c.id, c.name, c.email, c.role as user_role, tm.role as team_role,
                       tm.joined_at
                FROM team_members tm
                JOIN code c ON tm.user_id = c.id
                WHERE tm.team_id = %s
                ORDER BY tm.joined_at
            """, (team_id,))

            for row in cur.fetchall():
                member_id = row[0]

                # Get member's skills from their learning
                cur.execute("""
                    SELECT extracted_skills FROM learning 
                    WHERE user_id = %s AND extracted_skills IS NOT NULL
                """, (member_id,))

                all_skills = set()
                for skill_row in cur.fetchall():
                    skills = safe_json_loads(skill_row[0])
                    all_skills.update([s.strip() for s in skills if s])

                members.append({
                    'id': member_id,
                    'name': row[1],
                    'email': row[2],
                    'user_role': row[3],
                    'team_role': row[4],
                    'joined_at': row[5].strftime('%Y-%m-%d') if row[5] else '',
                    'skills': list(all_skills)[:8]
                })

            # Get team projects
            cur.execute("""
                SELECT tp.id, tp.project_title, tp.description, tp.status,
                       tp.required_skills, tp.created_at,
                       (SELECT COUNT(*) FROM team_tasks WHERE project_id = tp.id) as task_count,
                       (SELECT COUNT(*) FROM team_tasks WHERE project_id = tp.id AND status = 'Completed') as completed_tasks
                FROM team_projects tp
                WHERE tp.team_id = %s
                ORDER BY tp.created_at DESC
            """, (team_id,))

            for row in cur.fetchall():
                projects.append({
                    'id': row[0],
                    'title': row[1],
                    'description': row[2],
                    'status': row[3],
                    'required_skills': safe_json_loads(row[4]),
                    'created_at': row[5].strftime('%Y-%m-%d') if row[5] else '',
                    'task_count': row[6],
                    'completed_tasks': row[7],
                    'progress': int((row[7] / row[6] * 100)) if row[6] > 0 else 0
                })

            # Calculate team skill analytics
            all_team_skills = {}
            for member in members:
                for skill in member['skills']:
                    skill_lower = skill.lower()
                    if skill_lower in all_team_skills:
                        all_team_skills[skill_lower]['count'] += 1
                        all_team_skills[skill_lower]['members'].append(member['name'])
                    else:
                        all_team_skills[skill_lower] = {
                            'skill': skill,
                            'count': 1,
                            'members': [member['name']]
                        }

            team_skills = sorted(all_team_skills.values(), key=lambda x: x['count'], reverse=True)[:10]

            # Identify skill gaps
            project_skills_needed = set()
            for project in projects:
                if project['status'] != 'Completed':
                    for skill in project['required_skills']:
                        project_skills_needed.add(skill.lower())

            available_skills = set(all_team_skills.keys())
            missing_skills = project_skills_needed - available_skills
            skill_gaps = list(missing_skills)[:5]

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error loading team dashboard: {e}")
            flash("Error loading team dashboard.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('collaborative_workspace'))

    return render_template('team_dashboard.html',
                           team=team_info,
                           members=members,
                           projects=projects,
                           team_skills=team_skills,
                           skill_gaps=skill_gaps)


@app.route('/add_team_project/<int:team_id>', methods=['GET', 'POST'])
@login_required
def add_team_project(team_id):
    """Add a new team project"""
    user_id = session.get('user_id')

    if request.method == 'POST':
        project_title = request.form.get('project_title', '').strip()
        description = request.form.get('description', '').strip()
        technologies = request.form.get('technologies', '').strip()

        if not project_title or not description:
            flash("Project title and description are required.", "danger")
            return redirect(url_for('add_team_project', team_id=team_id))

        conn = get_db_connection()
        if not conn:
            flash("Database connection error.", "danger")
            return redirect(url_for('add_team_project', team_id=team_id))

        try:
            cur = conn.cursor()

            # Verify user is team member
            cur.execute("SELECT id FROM team_members WHERE team_id = %s AND user_id = %s",
                        (team_id, user_id))
            if not cur.fetchone():
                flash("You are not a member of this team.", "danger")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('collaborative_workspace'))

            # Analyze project with AI
            analysis = analyze_project_with_gemini(
                project_title,
                "Team Project",
                description,
                technologies
            )

            required_skills = analysis.get('required_skills', [])
            complexity = analysis.get('complexity', 'Moderate')
            technical_areas = analysis.get('technical_areas', [])

            # Create team project
            cur.execute("""
                INSERT INTO team_projects 
                (team_id, project_title, description, technologies, status,
                 required_skills, complexity, technical_areas, created_by, created_at)
                VALUES (%s, %s, %s, %s, 'Planning', %s, %s, %s, %s, NOW())
                RETURNING id
            """, (team_id, project_title, description, technologies,
                  json.dumps(required_skills), complexity, json.dumps(technical_areas), user_id))

            project_id = cur.fetchone()[0]
            conn.commit()
            cur.close()
            release_db_connection(conn)

            # Create notification for all team members
            conn = get_db_connection()
            cur = conn.cursor()
            cur.execute("SELECT user_id FROM team_members WHERE team_id = %s", (team_id,))
            team_members = cur.fetchall()

            # Get team name
            cur.execute("SELECT team_name FROM teams WHERE id = %s", (team_id,))
            team_name_result = cur.fetchone()
            team_name = team_name_result[0] if team_name_result else "Team"

            for member_id, in team_members:
                create_notification(
                    member_id,
                    f"New Team Project: {project_title}",
                    f"A new project '{project_title}' was added to your team '{team_name}'. Check it out!",
                    "team",
                    "medium",
                    {"team_name": team_name, "project_title": project_title, "project_id": project_id}
                )

            cur.close()
            release_db_connection(conn)

            flash("✨ Team project created successfully!", "success")
            return redirect(url_for('project_board', team_id=team_id, project_id=project_id))

        except Exception as e:
            conn.rollback()
            logger.error(f"Error creating team project: {e}")
            flash("Error creating project. Please try again.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('add_team_project', team_id=team_id))

    return render_template('add_team_project.html', team_id=team_id)


@app.route('/project_board/<int:team_id>/<int:project_id>')
@login_required
def project_board(team_id, project_id):
    """Kanban-style project board"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    project_info = None
    tasks = {'todo': [], 'in_progress': [], 'completed': []}
    team_members = []

    if conn:
        try:
            cur = conn.cursor()

            # Verify access
            cur.execute("SELECT id FROM team_members WHERE team_id = %s AND user_id = %s",
                        (team_id, user_id))
            if not cur.fetchone():
                flash("Access denied.", "danger")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('collaborative_workspace'))

            # Get project info
            cur.execute("""
                SELECT project_title, description, status, required_skills, complexity
                FROM team_projects
                WHERE id = %s AND team_id = %s
            """, (project_id, team_id))

            row = cur.fetchone()
            if row:
                project_info = {
                    'id': project_id,
                    'title': row[0],
                    'description': row[1],
                    'status': row[2],
                    'required_skills': safe_json_loads(row[3]),
                    'complexity': row[4]
                }

            # Get team members
            cur.execute("""
                SELECT c.id, c.name
                FROM team_members tm
                JOIN code c ON tm.user_id = c.id
                WHERE tm.team_id = %s
            """, (team_id,))

            for row in cur.fetchall():
                team_members.append({'id': row[0], 'name': row[1]})

            # Get tasks
            cur.execute("""
                SELECT tt.id, tt.task_title, tt.description, tt.status, tt.assigned_to,
                       tt.required_skills, tt.priority, tt.created_at,
                       c.name as assigned_name
                FROM team_tasks tt
                LEFT JOIN code c ON tt.assigned_to = c.id
                WHERE tt.project_id = %s
                ORDER BY tt.priority DESC, tt.created_at
            """, (project_id,))

            for row in cur.fetchall():
                task = {
                    'id': row[0],
                    'title': row[1],
                    'description': row[2],
                    'status': row[3],
                    'assigned_to': row[4],
                    'required_skills': safe_json_loads(row[5]),
                    'priority': row[6],
                    'created_at': row[7].strftime('%Y-%m-%d') if row[7] else '',
                    'assigned_name': row[8] if row[8] else 'Unassigned'
                }

                if task['status'] == 'To-Do':
                    tasks['todo'].append(task)
                elif task['status'] == 'In Progress':
                    tasks['in_progress'].append(task)
                elif task['status'] == 'Completed':
                    tasks['completed'].append(task)

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error loading project board: {e}")
            flash("Error loading project board.", "danger")
            if conn:
                release_db_connection(conn)
            return redirect(url_for('team_dashboard', team_id=team_id))

    return render_template('project_board.html',
                           team_id=team_id,
                           project=project_info,
                           tasks=tasks,
                           team_members=team_members)


@app.route('/add_task/<int:team_id>/<int:project_id>', methods=['POST'])
@login_required
def add_task(team_id, project_id):
    """Add a new task to project"""
    user_id = session.get('user_id')
    task_title = request.form.get('task_title', '').strip()
    description = request.form.get('description', '').strip()
    priority = request.form.get('priority', 'Medium')

    if not task_title:
        flash("Task title is required.", "danger")
        return redirect(url_for('project_board', team_id=team_id, project_id=project_id))

    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()

            # Simple skill extraction from task title and description
            text = f"{task_title} {description}".lower()
            common_skills = ['python', 'javascript', 'html', 'css', 'sql', 'react', 'flask',
                             'database', 'api', 'ui', 'ux', 'testing', 'documentation']
            required_skills = [skill for skill in common_skills if skill in text]

            cur.execute("""
                INSERT INTO team_tasks 
                (project_id, task_title, description, status, priority, required_skills, created_at)
                VALUES (%s, %s, %s, 'To-Do', %s, %s, NOW())
            """, (project_id, task_title, description, priority, json.dumps(required_skills)))

            conn.commit()
            cur.close()
            release_db_connection(conn)

            flash("Task added successfully!", "success")
        except Exception as e:
            conn.rollback()
            logger.error(f"Error adding task: {e}")
            flash("Error adding task.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('project_board', team_id=team_id, project_id=project_id))


@app.route('/update_task_status/<int:task_id>/<status>')
@login_required
def update_task_status(task_id, status):
    """Update task status"""
    team_id = request.args.get('team_id')
    project_id = request.args.get('project_id')

    valid_statuses = ['To-Do', 'In Progress', 'Completed']
    if status not in valid_statuses:
        flash("Invalid status.", "danger")
        return redirect(url_for('project_board', team_id=team_id, project_id=project_id))

    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute("UPDATE team_tasks SET status = %s WHERE id = %s", (status, task_id))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            flash("Task status updated!", "success")
        except Exception as e:
            conn.rollback()
            logger.error(f"Error updating task: {e}")
            flash("Error updating task.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('project_board', team_id=team_id, project_id=project_id))


@app.route('/assign_task/<int:task_id>/<int:member_id>')
@login_required
def assign_task(task_id, member_id):
    """Assign task to team member"""
    team_id = request.args.get('team_id')
    project_id = request.args.get('project_id')

    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute("UPDATE team_tasks SET assigned_to = %s WHERE id = %s", (member_id, task_id))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            flash("Task assigned successfully!", "success")
        except Exception as e:
            conn.rollback()
            logger.error(f"Error assigning task: {e}")
            flash("Error assigning task.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('project_board', team_id=team_id, project_id=project_id))


@app.route('/ai_task_assignment/<int:team_id>/<int:project_id>')
@login_required
def ai_task_assignment(team_id, project_id):
    """AI-powered automatic task assignment"""
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()

            # Get team members with skills
            cur.execute("""
                SELECT c.id, c.name, l.extracted_skills
                FROM team_members tm
                JOIN code c ON tm.user_id = c.id
                LEFT JOIN learning l ON l.user_id = c.id
                WHERE tm.team_id = %s
            """, (team_id,))

            members_data = {}
            for row in cur.fetchall():
                member_id = row[0]
                if member_id not in members_data:
                    members_data[member_id] = {'id': member_id, 'name': row[1], 'skills': set()}
                if row[2]:
                    skills = safe_json_loads(row[2])
                    members_data[member_id]['skills'].update([s.lower() for s in skills if s])

            team_members = [
                {'id': m['id'], 'name': m['name'], 'skills': list(m['skills'])}
                for m in members_data.values()
            ]

            # Get unassigned tasks
            cur.execute("""
                SELECT id, task_title, required_skills
                FROM team_tasks
                WHERE project_id = %s AND assigned_to IS NULL AND status != 'Completed'
            """, (project_id,))

            tasks = []
            for row in cur.fetchall():
                tasks.append({
                    'id': row[0],
                    'title': row[1],
                    'required_skills': safe_json_loads(row[2])
                })

            if not tasks:
                flash("No unassigned tasks found.", "info")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('project_board', team_id=team_id, project_id=project_id))

            # Get AI assignments
            ai_result = assign_tasks_with_ai(team_members, tasks)

            # Apply assignments
            assigned_count = 0
            for assignment in ai_result.get('assignments', []):
                task_id = tasks[assignment['task_id']]['id']
                member_name = assignment['member_name']

                # Find member id by name
                member_id = next((m['id'] for m in team_members if m['name'] == member_name), None)

                if member_id:
                    cur.execute("UPDATE team_tasks SET assigned_to = %s WHERE id = %s",
                                (member_id, task_id))
                    assigned_count += 1

            conn.commit()
            cur.close()
            release_db_connection(conn)

            flash(f"✨ AI assigned {assigned_count} tasks successfully!", "success")

        except Exception as e:
            conn.rollback()
            logger.error(f"Error with AI task assignment: {e}")
            flash("Error with AI task assignment.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('project_board', team_id=team_id, project_id=project_id))


@app.route('/team_chat/<int:team_id>', methods=['GET', 'POST'])
@login_required
def team_chat(team_id):
    """Team collaboration chat with AI assistant"""
    user_id = session.get('user_id')
    user_name = session.get('user_name', 'User')

    if request.method == 'POST':
        message = request.form.get('message', '').strip()

        if not message:
            return redirect(url_for('team_chat', team_id=team_id))

        conn = get_db_connection()
        if conn:
            try:
                cur = conn.cursor()

                # Save user message
                cur.execute("""
                    INSERT INTO team_chat (team_id, user_id, message, is_ai, created_at)
                    VALUES (%s, %s, %s, FALSE, NOW())
                """, (team_id, user_id, message))

                # Check if message is directed to AI (starts with @AI or contains "AI")
                if message.lower().startswith('@ai') or 'ai help' in message.lower():
                    # Get team context
                    cur.execute("""
                        SELECT project_title, status, required_skills
                        FROM team_projects
                        WHERE team_id = %s
                        ORDER BY created_at DESC
                        LIMIT 3
                    """, (team_id,))

                    projects = cur.fetchall()
                    context = "Team Projects:\n"
                    for proj in projects:
                        context += f"- {proj[0]} ({proj[1]})\n"

                    ai_prompt = f"""You are an AI assistant helping a collaborative team. 

Team Context:
{context}

Team Member Question: {message}

Provide helpful, actionable advice in 2-3 sentences. Be friendly and encouraging."""

                    try:
                        if model:
                            response = model.generate_content(ai_prompt)
                            ai_response = clean_ai_response(response.text.strip())
                        else:
                            ai_response = "I'm here to help your team! For best results, please configure the AI API key in settings."

                        # Save AI response
                        cur.execute("""
                            INSERT INTO team_chat (team_id, user_id, message, is_ai, created_at)
                            VALUES (%s, NULL, %s, TRUE, NOW())
                        """, (team_id, ai_response))
                    except Exception as e:
                        logger.error(f"AI response error: {e}")

                conn.commit()
                cur.close()
                release_db_connection(conn)

            except Exception as e:
                conn.rollback()
                logger.error(f"Error saving chat message: {e}")
                if conn:
                    release_db_connection(conn)

        return redirect(url_for('team_chat', team_id=team_id))

    # GET request - load chat
    conn = get_db_connection()
    messages = []
    team_name = ""

    if conn:
        try:
            cur = conn.cursor()

            # Get team name
            cur.execute("SELECT team_name FROM teams WHERE id = %s", (team_id,))
            row = cur.fetchone()
            team_name = row[0] if row else "Team"

            # Get chat messages
            cur.execute("""
                SELECT tc.message, tc.is_ai, tc.created_at, c.name as user_name
                FROM team_chat tc
                LEFT JOIN code c ON tc.user_id = c.id
                WHERE tc.team_id = %s
                ORDER BY tc.created_at ASC
            """, (team_id,))

            for row in cur.fetchall():
                messages.append({
                    'message': row[0],
                    'is_ai': row[1],
                    'timestamp': row[2].strftime('%I:%M %p') if row[2] else '',
                    'user_name': row[3] if row[3] else 'AI Assistant'
                })

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error loading team chat: {e}")
            if conn:
                release_db_connection(conn)

    return render_template('team_chat.html',
                           team_id=team_id,
                           team_name=team_name,
                           messages=messages)


@app.route('/leave_team/<int:team_id>')
@login_required
def leave_team(team_id):
    """Leave a team"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()

            # Check if user is the creator
            cur.execute("SELECT creator_id FROM teams WHERE id = %s", (team_id,))
            row = cur.fetchone()

            if row and row[0] == user_id:
                flash("Team creator cannot leave. Delete the team instead.", "warning")
                cur.close()
                release_db_connection(conn)
                return redirect(url_for('team_dashboard', team_id=team_id))

            # Remove user from team
            cur.execute("DELETE FROM team_members WHERE team_id = %s AND user_id = %s",
                        (team_id, user_id))

            conn.commit()
            cur.close()
            release_db_connection(conn)

            flash("You have left the team.", "info")

        except Exception as e:
            conn.rollback()
            logger.error(f"Error leaving team: {e}")
            flash("Error leaving team.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('collaborative_workspace'))


@app.route('/clear_chat', methods=['POST'])
@login_required
def clear_chat():
    """Clear chat history for current user"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM chat WHERE user_id = %s", (user_id,))
            conn.commit()
            cur.close()
            release_db_connection(conn)
            flash("Chat history cleared successfully.", "success")
        except Exception as e:
            logger.error(f"Error clearing chat: {e}")
            flash("Error clearing chat history.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('ai_mentor'))


@app.route('/delete_course/<int:course_id>')
@login_required
def delete_course(course_id):
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM learning WHERE id = %s AND user_id = %s", (course_id, user_id))
            conn.commit()
            logger.info(f"Course {course_id} deleted by user {user_id}")
            cur.close()
            release_db_connection(conn)
            flash("Course deleted successfully.", "success")
        except Exception as e:
            logger.error(f"Error deleting course: {e}")
            flash("Error deleting course.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('course_view'))


@app.route('/delete_project/<int:project_id>')
@login_required
def delete_project(project_id):
    user_id = session.get('user_id')
    conn = get_db_connection()

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("DELETE FROM work WHERE id = %s AND user_id = %s", (project_id, user_id))
            conn.commit()
            logger.info(f"Project {project_id} deleted by user {user_id}")
            cur.close()
            release_db_connection(conn)
            flash("Project deleted successfully.", "success")
        except Exception as e:
            logger.error(f"Error deleting project: {e}")
            flash("Error deleting project.", "danger")
            if conn:
                release_db_connection(conn)

    return redirect(url_for('project_view'))


@app.route('/visual_map')
@login_required
def visual_map():
    """Visual Knowledge Map page"""
    return render_template('visual.html')


@app.route('/api/knowledge_map_data')
@login_required
def knowledge_map_data():
    """API endpoint to provide data for the knowledge map"""
    user_id = session.get('user_id')
    conn = get_db_connection()

    courses_data = []
    projects_data = []

    if conn:
        try:
            cur = conn.cursor()

            cur.execute(
                """SELECT course_title, extracted_skills, difficulty, status 
                FROM learning WHERE user_id = %s AND extracted_skills IS NOT NULL 
                ORDER BY created_at DESC""",
                (user_id,)
            )
            courses = cur.fetchall()

            for course in courses:
                skills = safe_json_loads(course[1])
                if skills:
                    courses_data.append({
                        'title': course[0],
                        'skills': skills,
                        'difficulty': course[2] or 'Intermediate',
                        'status': course[3] or 'In Progress'
                    })

            cur.execute(
                """SELECT project_title, required_skills, project_type, complexity, status 
                FROM work WHERE user_id = %s AND required_skills IS NOT NULL 
                ORDER BY created_at DESC""",
                (user_id,)
            )
            projects = cur.fetchall()

            for project in projects:
                skills = safe_json_loads(project[1])
                if skills:
                    projects_data.append({
                        'title': project[0],
                        'skills': skills,
                        'type': project[2] or 'General',
                        'complexity': project[3] or 'Moderate',
                        'status': project[4] or 'In Progress'
                    })

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error fetching knowledge map data: {e}")
            if conn:
                release_db_connection(conn)

    return {
        'courses': courses_data,
        'projects': projects_data
    }


@app.route('/api/recent_notifications')
@login_required
def recent_notifications():
    """Get recent notifications for dropdown"""
    user_id = session.get('user_id')
    conn = get_db_connection()
    notifications = []

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("""
                SELECT id, title, message, notification_type, is_read, created_at
                FROM alert 
                WHERE user_id = %s 
                ORDER BY created_at DESC 
                LIMIT 5
            """, (user_id,))

            for row in cur.fetchall():
                time_ago = get_time_ago(row[5])
                notifications.append({
                    'id': row[0],
                    'title': row[1],
                    'message': row[2],
                    'type': row[3],
                    'is_read': row[4],
                    'time_ago': time_ago
                })

            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error loading recent notifications: {e}")
            if conn:
                release_db_connection(conn)

    return jsonify(notifications)


@app.route('/api/unread_notification_count')
@login_required
def unread_notification_count():
    """Get unread notification count"""
    user_id = session.get('user_id')
    conn = get_db_connection()
    count = 0

    if conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM alert WHERE user_id = %s AND is_read = FALSE", (user_id,))
            result = cur.fetchone()
            count = result[0] if result else 0
            cur.close()
            release_db_connection(conn)
        except Exception as e:
            logger.error(f"Error counting unread notifications: {e}")
            if conn:
                release_db_connection(conn)

    return jsonify({'count': count})


def get_time_ago(timestamp):
    """Convert timestamp to relative time string"""
    now = datetime.now()
    diff = now - timestamp

    if diff.days > 0:
        return f"{diff.days}d ago"
    elif diff.seconds >= 3600:
        hours = diff.seconds // 3600
        return f"{hours}h ago"
    elif diff.seconds >= 60:
        minutes = diff.seconds // 60
        return f"{minutes}m ago"
    else:
        return "Just now"


@app.route('/logout')
def logout():
    user_id = session.get('user_id')
    logger.info(f"👋 User {user_id} logged out")
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect(url_for('home'))


# ==================== LEARNING CALENDAR ROUTES ====================

@app.route('/api/calendar/events', methods=['GET'])
@login_required
def get_calendar_events():
    """Get all calendar events for the user"""
    user_id = session.get('user_id')
    month = request.args.get('month')
    year = request.args.get('year')

    conn = get_db_connection()
    events = []

    if conn:
        try:
            cur = conn.cursor()

            if month and year:
                # Get events for specific month
                cur.execute("""
                    SELECT id, event_date, event_title, event_type, description, 
                           status, created_at
                    FROM calendar_events
                    WHERE user_id = %s 
                    AND EXTRACT(MONTH FROM event_date) = %s 
                    AND EXTRACT(YEAR FROM event_date) = %s
                    ORDER BY event_date ASC
                """, (user_id, month, year))
            else:
                # Get all events
                cur.execute("""
                    SELECT id, event_date, event_title, event_type, description, 
                           status, created_at
                    FROM calendar_events
                    WHERE user_id = %s
                    ORDER BY event_date ASC
                """, (user_id,))

            for row in cur.fetchall():
                events.append({
                    'id': row[0],
                    'date': row[1].strftime('%Y-%m-%d'),
                    'title': row[2],
                    'type': row[3],
                    'description': row[4],
                    'status': row[5],
                    'created_at': row[6].strftime('%Y-%m-%d %H:%M') if row[6] else ''
                })

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error fetching calendar events: {e}")
            if conn:
                release_db_connection(conn)

    return jsonify(events)


@app.route('/api/calendar/events', methods=['POST'])
@login_required
def create_calendar_event():
    """Create a new calendar event"""
    user_id = session.get('user_id')
    data = request.get_json()

    event_date = data.get('date')
    event_title = data.get('title', '').strip()
    event_type = data.get('type', 'learning')
    description = data.get('description', '').strip()
    status = data.get('status', 'pending')

    if not event_date or not event_title:
        return jsonify({'success': False, 'message': 'Date and title are required'}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({'success': False, 'message': 'Database error'}), 500

    try:
        cur = conn.cursor()

        cur.execute("""
            INSERT INTO calendar_events 
            (user_id, event_date, event_title, event_type, description, status, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            RETURNING id
        """, (user_id, event_date, event_title, event_type, description, status))

        event_id = cur.fetchone()[0]
        conn.commit()

        # Create notification
        create_notification(
            user_id,
            f"Calendar Event Added",
            f"New {event_type} event '{event_title}' scheduled for {event_date}",
            "learning",
            "medium",
            {"event_title": event_title, "event_date": event_date}
        )

        cur.close()
        release_db_connection(conn)

        return jsonify({
            'success': True,
            'message': 'Event created successfully',
            'event_id': event_id
        }), 201

    except Exception as e:
        conn.rollback()
        logger.error(f"Error creating calendar event: {e}")
        if conn:
            release_db_connection(conn)
        return jsonify({'success': False, 'message': 'Error creating event'}), 500


@app.route('/api/calendar/events/<int:event_id>', methods=['PUT'])
@login_required
def update_calendar_event(event_id):
    """Update calendar event"""
    user_id = session.get('user_id')
    data = request.get_json()

    conn = get_db_connection()
    if not conn:
        return jsonify({'success': False, 'message': 'Database error'}), 500

    try:
        cur = conn.cursor()

        # Verify ownership
        cur.execute("SELECT id FROM calendar_events WHERE id = %s AND user_id = %s",
                    (event_id, user_id))
        if not cur.fetchone():
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': False, 'message': 'Event not found'}), 404

        # Update event
        update_fields = []
        params = []

        if 'title' in data:
            update_fields.append("event_title = %s")
            params.append(data['title'])
        if 'description' in data:
            update_fields.append("description = %s")
            params.append(data['description'])
        if 'status' in data:
            update_fields.append("status = %s")
            params.append(data['status'])
        if 'type' in data:
            update_fields.append("event_type = %s")
            params.append(data['type'])
        if 'date' in data:
            update_fields.append("event_date = %s")
            params.append(data['date'])

        if update_fields:
            params.extend([event_id, user_id])
            query = f"UPDATE calendar_events SET {', '.join(update_fields)} WHERE id = %s AND user_id = %s"
            cur.execute(query, params)
            conn.commit()

        cur.close()
        release_db_connection(conn)

        return jsonify({'success': True, 'message': 'Event updated successfully'})

    except Exception as e:
        conn.rollback()
        logger.error(f"Error updating calendar event: {e}")
        if conn:
            release_db_connection(conn)
        return jsonify({'success': False, 'message': 'Error updating event'}), 500


@app.route('/api/calendar/events/<int:event_id>', methods=['DELETE'])
@login_required
def delete_calendar_event(event_id):
    """Delete calendar event"""
    user_id = session.get('user_id')

    conn = get_db_connection()
    if not conn:
        return jsonify({'success': False, 'message': 'Database error'}), 500

    try:
        cur = conn.cursor()

        cur.execute("DELETE FROM calendar_events WHERE id = %s AND user_id = %s",
                    (event_id, user_id))

        if cur.rowcount == 0:
            cur.close()
            release_db_connection(conn)
            return jsonify({'success': False, 'message': 'Event not found'}), 404

        conn.commit()
        cur.close()
        release_db_connection(conn)

        return jsonify({'success': True, 'message': 'Event deleted successfully'})

    except Exception as e:
        conn.rollback()
        logger.error(f"Error deleting calendar event: {e}")
        if conn:
            release_db_connection(conn)
        return jsonify({'success': False, 'message': 'Error deleting event'}), 500


@app.route('/api/calendar/streak', methods=['GET'])
@login_required
def get_learning_streak():
    """Calculate user's learning streak"""
    user_id = session.get('user_id')

    conn = get_db_connection()
    if not conn:
        return jsonify({'streak': 0, 'total_days': 0})

    try:
        cur = conn.cursor()

        # Get all event dates with completed status
        cur.execute("""
            SELECT DISTINCT DATE(event_date) as event_day
            FROM calendar_events
            WHERE user_id = %s AND status = 'completed'
            ORDER BY event_day DESC
        """, (user_id,))

        dates = [row[0] for row in cur.fetchall()]

        if not dates:
            cur.close()
            release_db_connection(conn)
            return jsonify({'streak': 0, 'total_days': 0})

        # Calculate streak
        today = datetime.now().date()
        current_streak = 0

        # Check if today or yesterday has activity
        if dates[0] >= today - timedelta(days=1):
            current_streak = 1
            last_date = dates[0]

            for date in dates[1:]:
                # Check if consecutive day
                if (last_date - date).days == 1:
                    current_streak += 1
                    last_date = date
                else:
                    break

        cur.close()
        release_db_connection(conn)

        return jsonify({
            'streak': current_streak,
            'total_days': len(dates),
            'last_activity': dates[0].strftime('%Y-%m-%d') if dates else None
        })

    except Exception as e:
        logger.error(f"Error calculating streak: {e}")
        if conn:
            release_db_connection(conn)
        return jsonify({'streak': 0, 'total_days': 0})


@app.route('/api/calendar/summary', methods=['GET'])
@login_required
def get_calendar_summary():
    """Get calendar summary statistics"""
    user_id = session.get('user_id')
    month = request.args.get('month', datetime.now().month)
    year = request.args.get('year', datetime.now().year)

    conn = get_db_connection()
    summary = {
        'total_events': 0,
        'completed': 0,
        'pending': 0,
        'upcoming': 0,
        'overdue': 0
    }

    if conn:
        try:
            cur = conn.cursor()
            today = datetime.now().date()

            # Total events this month
            cur.execute("""
                SELECT COUNT(*) FROM calendar_events
                WHERE user_id = %s 
                AND EXTRACT(MONTH FROM event_date) = %s 
                AND EXTRACT(YEAR FROM event_date) = %s
            """, (user_id, month, year))
            summary['total_events'] = cur.fetchone()[0]

            # Completed
            cur.execute("""
                SELECT COUNT(*) FROM calendar_events
                WHERE user_id = %s AND status = 'completed'
                AND EXTRACT(MONTH FROM event_date) = %s 
                AND EXTRACT(YEAR FROM event_date) = %s
            """, (user_id, month, year))
            summary['completed'] = cur.fetchone()[0]

            # Pending (future)
            cur.execute("""
                SELECT COUNT(*) FROM calendar_events
                WHERE user_id = %s AND status = 'pending' AND event_date >= %s
            """, (user_id, today))
            summary['pending'] = cur.fetchone()[0]

            # Upcoming (next 7 days)
            cur.execute("""
                SELECT COUNT(*) FROM calendar_events
                WHERE user_id = %s AND status = 'pending' 
                AND event_date BETWEEN %s AND %s
            """, (user_id, today, today + timedelta(days=7)))
            summary['upcoming'] = cur.fetchone()[0]

            # Overdue
            cur.execute("""
                SELECT COUNT(*) FROM calendar_events
                WHERE user_id = %s AND status = 'pending' AND event_date < %s
            """, (user_id, today))
            summary['overdue'] = cur.fetchone()[0]

            cur.close()
            release_db_connection(conn)

        except Exception as e:
            logger.error(f"Error getting calendar summary: {e}")
            if conn:
                release_db_connection(conn)

    return jsonify(summary)


@app.errorhandler(404)
def not_found(e):
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <title>404 - Page Not Found</title>
        <style>
            body { font-family: Arial, sans-serif; text-align: center; padding: 50px; background: #f5f7fa; }
            h1 { color: #666; font-size: 3rem; }
            a { color: #667eea; text-decoration: none; font-weight: bold; }
        </style>
    </head>
    <body>
        <h1>404 - Page Not Found</h1>
        <p>The page you are looking for does not exist.</p>
        <a href="/">Return to Home</a>
    </body>
    </html>
    """, 404


@app.errorhandler(500)
def internal_error(e):
    logger.error(f"Internal server error: {e}")
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <title>500 - Internal Server Error</title>
        <style>
            body { font-family: Arial, sans-serif; text-align: center; padding: 50px; background: #f5f7fa; }
            h1 { color: #d00; font-size: 3rem; }
            a { color: #667eea; text-decoration: none; font-weight: bold; }
        </style>
    </head>
    <body>
        <h1>500 - Internal Server Error</h1>
        <p>Something went wrong on our server. Please try again later.</p>
        <a href="/">Return to Home</a>
    </body>
    </html>
    """, 500


# Cleanup function
def cleanup():
    """Cleanup function to close database pool"""
    if db_pool:
        db_pool.closeall()
    if scheduler and scheduler.running:
        scheduler.shutdown()
    logger.info("Application shutdown complete")


atexit.register(cleanup)

# Initialize database on app startup
if __name__ == '__main__':
    # Initialize database first
    logger.info("🚀 Starting application...")
    logger.info("📊 Initializing database...")

    if initialize_database():
        logger.info("✅ Database initialization successful!")
    else:
        logger.warning("⚠️ Database initialization may have failed or tables already exist")

    # Create uploads directory if it doesn't exist
    if not os.path.exists('uploads'):
        os.makedirs('uploads')

    # Set debug mode based on environment
    debug_mode = os.environ.get('DEBUG', 'False').lower() == 'true'
    port = int(os.environ.get('PORT', 5000))

    app.run(debug=debug_mode, host='0.0.0.0', port=port)
else:
    # For gunicorn deployment
    logger.info("🚀 Starting application with gunicorn...")
    logger.info("📊 Initializing database...")

    if initialize_database():
        logger.info("✅ Database initialization successful!")
    else:
        logger.warning("⚠️ Database initialization may have failed or tables already exist")