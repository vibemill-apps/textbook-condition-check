import os
from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, flash, session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from dotenv import load_dotenv
from PIL import Image
import imagehash
import uuid
import json

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-change-in-production')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///marketplace.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'static', 'uploads')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB max upload

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# ---------- Models ----------
class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    credits = db.Column(db.Integer, default=500)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # relationships
    textbooks = db.relationship('Textbook', backref='seller', lazy=True)
    rentals_as_renter = db.relationship('Rental', foreign_keys='Rental.renter_id', backref='renter', lazy=True)
    rentals_as_owner = db.relationship('Rental', foreign_keys='Rental.owner_id', backref='owner', lazy=True)

class Textbook(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(200), nullable=False)
    author = db.Column(db.String(200), nullable=False)
    isbn = db.Column(db.String(20))
    description = db.Column(db.Text)
    condition_description = db.Column(db.Text)
    rental_price = db.Column(db.Float, nullable=False)
    deposit_amount = db.Column(db.Float, nullable=False)
    status = db.Column(db.String(20), default='available')  # available, rented, sold
    seller_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    condition_photos = db.relationship('ConditionPhoto', backref='textbook', lazy=True)
    rentals = db.relationship('Rental', backref='textbook', lazy=True)

class ConditionPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    textbook_id = db.Column(db.Integer, db.ForeignKey('textbook.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

class Rental(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    textbook_id = db.Column(db.Integer, db.ForeignKey('textbook.id'), nullable=False)
    renter_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    owner_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    start_date = db.Column(db.DateTime, default=datetime.utcnow)
    end_date = db.Column(db.DateTime)
    status = db.Column(db.String(30), default='active')  # active, return_requested, completed, disputed
    deposit_held = db.Column(db.Float, nullable=False)
    deposit_refund_amount = db.Column(db.Float, default=0.0)
    damage_score = db.Column(db.Float, default=0.0)
    damage_details = db.Column(db.Text)  # JSON list of damages
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    return_photos = db.relationship('ReturnPhoto', backref='rental', lazy=True)

class ReturnPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    rental_id = db.Column(db.Integer, db.ForeignKey('rental.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)

class Transaction(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    amount = db.Column(db.Float, nullable=False)  # positive = credit, negative = debit
    description = db.Column(db.String(200))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    user = db.relationship('User', backref='transactions')

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ---------- Helper functions ----------
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def save_upload(file, subfolder):
    if file and allowed_file(file.filename):
        ext = file.filename.rsplit('.', 1)[1].lower()
        unique_name = f"{uuid.uuid4().hex}.{ext}"
        folder = os.path.join(app.config['UPLOAD_FOLDER'], subfolder)
        os.makedirs(folder, exist_ok=True)
        filepath = os.path.join(folder, unique_name)
        file.save(filepath)
        # Return relative path from static/ for URL display
        return f"uploads/{subfolder}/{unique_name}"
    return None

def assess_damage(rental):
    textbook = rental.textbook
    original_photos = textbook.condition_photos
    if not original_photos:
        return None, "No original condition photos to compare."

    # Load original image hashes
    origin_hashes = []
    for photo in original_photos:
        try:
            img = Image.open(os.path.join(app.root_path, 'static', photo.filename))
            origin_hashes.append(imagehash.phash(img))
        except Exception as e:
            continue
    if not origin_hashes:
        return None, "Could not process original condition photos."

    return_photos = rental.return_photos
    if not return_photos:
        return None, "No return photos uploaded yet."

    return_hashes = []
    for photo in return_photos:
        try:
            img = Image.open(os.path.join(app.root_path, 'static', photo.filename))
            return_hashes.append(imagehash.phash(img))
        except Exception:
            continue
    if not return_hashes:
        return None, "Could not process return photos."

    # Compare: for each return hash, min distance to any original hash
    distances = []
    for r_hash in return_hashes:
        min_dist = min((r_hash - o_hash) for o_hash in origin_hashes)
        distances.append(min_dist)
    avg_distance = sum(distances) / len(distances)
    max_dist = 64  # phash hash length
    damage_pct = min(100.0, (avg_distance / max_dist) * 100)

    # Generate damage descriptions based on percentage
    damages = []
    if damage_pct > 10:
        damages.append("Slight edge wear on the cover")
    if damage_pct > 25:
        damages.append("A few highlighter strokes or pencil notes")
    if damage_pct > 40:
        damages.append("Spine creases or a curled cover")
    if damage_pct > 60:
        damages.append("Water rings or stained pages")
    if damage_pct > 80:
        damages.append("Torn pages or a loose binding")
    if not damages:
        damages.append("Book came back looking just as it left!")

    return {
        'damage_score': round(damage_pct, 1),
        'damages': damages,
        'avg_distance': round(avg_distance, 2)
    }, None

def process_return_assessment(rental):
    # Ensure both parties have uploaded at least one return photo
    return_photos = rental.return_photos
    renter_uploaded = any(p.user_id == rental.renter_id for p in return_photos)
    owner_uploaded = any(p.user_id == rental.owner_id for p in return_photos)
    if not (renter_uploaded and owner_uploaded):
        return False, "Both sides still need to snap a photo of the returned book."

    assessment, error = assess_damage(rental)
    if error:
        rental.status = 'disputed'
        db.session.commit()
        return False, error

    deposit = rental.deposit_held
    damage_ratio = assessment['damage_score'] / 100.0
    damage_fee = round(deposit * damage_ratio, 2)
    refund_amount = round(deposit - damage_fee, 2)

    # Update rental
    rental.damage_score = assessment['damage_score']
    rental.damage_details = json.dumps(assessment['damages'])
    rental.deposit_refund_amount = refund_amount
    rental.status = 'completed'

    # Adjust credits: refund to renter, damage fee to owner
    renter = User.query.get(rental.renter_id)
    owner = User.query.get(rental.owner_id)
    if refund_amount > 0:
        renter.credits += refund_amount
        db.session.add(Transaction(user_id=renter.id, amount=refund_amount, description=f"Deposit refund for textbook '{rental.textbook.title}' (damage {assessment['damage_score']}%)"))
    if damage_fee > 0:
        owner.credits += damage_fee
        db.session.add(Transaction(user_id=owner.id, amount=damage_fee, description=f"Damage compensation for '{rental.textbook.title}'"))
    db.session.commit()
    return True, assessment

# ---------- Routes ----------
@app.route('/')
def index():
    search = request.args.get('search', '')
    query = Textbook.query.filter_by(status='available')
    if search:
        like = f"%{search}%"
        query = query.filter(db.or_(Textbook.title.ilike(like), Textbook.author.ilike(like), Textbook.isbn.ilike(like)))
    textbooks = query.order_by(Textbook.created_at.desc()).all()
    return render_template('index.html', textbooks=textbooks, search=search)

@app.route('/items/<int:item_id>')
def item_detail(item_id):
    textbook = Textbook.query.get_or_404(item_id)
    return render_template('item_detail.html', textbook=textbook)

@app.route('/post', methods=['POST'])
@login_required
def post_item():
    title = request.form.get('title')
    author = request.form.get('author')
    isbn = request.form.get('isbn')
    description = request.form.get('description')
    condition_desc = request.form.get('condition_description')
    rental_price = request.form.get('rental_price')
    deposit_amount = request.form.get('deposit_amount')
    if not all([title, author, rental_price, deposit_amount]):
        flash('We need the title, author, rental price, and deposit amount to list your book.', 'danger')
        return redirect(url_for('index'))
    try:
        rental_price = float(rental_price)
        deposit_amount = float(deposit_amount)
    except ValueError:
        flash('Please check your numbers – both price and deposit must be valid credit amounts.', 'danger')
        return redirect(url_for('index'))
    textbook = Textbook(
        title=title,
        author=author,
        isbn=isbn,
        description=description,
        condition_description=condition_desc,
        rental_price=rental_price,
        deposit_amount=deposit_amount,
        seller_id=current_user.id
    )
    db.session.add(textbook)
    db.session.flush()  # to get textbook.id
    # Handle condition photos upload (multiple files)
    files = request.files.getlist('condition_photos')
    for file in files:
        if file and allowed_file(file.filename):
            filename = save_upload(file, 'conditions')
            if filename:
                photo = ConditionPhoto(textbook_id=textbook.id, filename=filename)
                db.session.add(photo)
    db.session.commit()
    flash('Your textbook is now listed! Snap a photo of its condition for a fair damage-check later.', 'success')
    return redirect(url_for('index'))

@app.route('/rent/<int:item_id>', methods=['POST'])
@login_required
def rent_book(item_id):
    textbook = Textbook.query.get_or_404(item_id)
    if textbook.seller_id == current_user.id:
        flash('You cannot rent your own book – maybe lend it to a friend instead!', 'danger')
        return redirect(url_for('item_detail', item_id=item_id))
    if textbook.status != 'available':
        flash('Sorry, this book just got snapped up. Try searching for another one.', 'danger')
        return redirect(url_for('item_detail', item_id=item_id))
    total_cost = textbook.rental_price + textbook.deposit_amount
    if current_user.credits < total_cost:
        flash(f'Your balance is {current_user.credits} credits. You need {total_cost} credits (rental {textbook.rental_price} + deposit {textbook.deposit_amount}).', 'danger')
        return redirect(url_for('item_detail', item_id=item_id))

    # Deduct credits from renter
    current_user.credits -= total_cost
    db.session.add(Transaction(user_id=current_user.id, amount=-total_cost, description=f"Rental of '{textbook.title}'"))
    # Transfer rental price to owner, deposit held in escrow (we just hold it in Rental record)
    owner = User.query.get(textbook.seller_id)
    owner.credits += textbook.rental_price
    db.session.add(Transaction(user_id=owner.id, amount=textbook.rental_price, description=f"Rental income for '{textbook.title}'"))

    rental = Rental(
        textbook_id=textbook.id,
        renter_id=current_user.id,
        owner_id=textbook.seller_id,
        deposit_held=textbook.deposit_amount,
        status='active'
    )
    textbook.status = 'rented'
    db.session.add(rental)
    db.session.commit()
    flash('Book rented! When you\'re done, request a return and both sides can snap photos for a fair deposit check.', 'success')
    return redirect(url_for('rentals'))

@app.route('/rentals')
@login_required
def rentals():
    rental_id = request.args.get('id', type=int)
    if rental_id:
        rental = Rental.query.get_or_404(rental_id)
        # Ensure current user is involved
        if current_user.id not in [rental.renter_id, rental.owner_id]:
            flash('Access denied.', 'danger')
            return redirect(url_for('rentals'))
        return render_template('rentals.html', rental=rental)
    else:
        # List rentals for current user
        as_renter = Rental.query.filter_by(renter_id=current_user.id).order_by(Rental.created_at.desc()).all()
        as_owner = Rental.query.filter_by(owner_id=current_user.id).order_by(Rental.created_at.desc()).all()
        return render_template('rentals.html', rentals_as_renter=as_renter, rentals_as_owner=as_owner, rental=None)

@app.route('/rentals/<int:rental_id>/request-return', methods=['POST'])
@login_required
def request_return(rental_id):
    rental = Rental.query.get_or_404(rental_id)
    if current_user.id != rental.renter_id:
        flash('Only the renter can kick off the return process.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    if rental.status != 'active':
        flash('This rental isn\'t active anymore.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    rental.status = 'return_requested'
    db.session.commit()
    flash('Return requested! Now both you and the owner should upload a photo of the book\'s current condition.', 'info')
    return redirect(url_for('rentals', id=rental_id))

@app.route('/rentals/<int:rental_id>/upload-return', methods=['POST'])
@login_required
def upload_return_photo(rental_id):
    rental = Rental.query.get_or_404(rental_id)
    if current_user.id not in [rental.renter_id, rental.owner_id]:
        flash('Not authorized.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    if rental.status not in ['return_requested', 'completed', 'disputed']:
        flash('You can only upload photos after a return has been requested.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    if rental.status == 'completed':
        flash('This rental is already settled – no more photos needed.', 'info')
        return redirect(url_for('rentals', id=rental_id))
    file = request.files.get('return_photo')
    if not file or not allowed_file(file.filename):
        flash('Please select a valid image file – we accept JPG or PNG.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    filename = save_upload(file, 'returns')
    if not filename:
        flash('Hmm, we couldn\'t save that image. Try a different photo.', 'danger')
        return redirect(url_for('rentals', id=rental_id))
    photo = ReturnPhoto(rental_id=rental.id, user_id=current_user.id, filename=filename)
    db.session.add(photo)
    db.session.commit()
    # Try to process assessment if both uploaded
    success, result = process_return_assessment(rental)
    if success:
        flash('Both sides have checked in! Here\'s our damage assessment.', 'success')
    else:
        flash('Photo uploaded. ' + (result if result else ''), 'info')
    return redirect(url_for('rentals', id=rental_id))

@app.route('/register', methods=['POST'])
def register():
    username = request.form.get('username')
    email = request.form.get('email')
    password = request.form.get('password')
    if not username or not email or not password:
        flash('All fields are required – don\'t skip any.', 'danger')
        return redirect(url_for('index'))
    if User.query.filter_by(username=username).first() or User.query.filter_by(email=email).first():
        flash('Username or email already exists – try a different one.', 'danger')
        return redirect(url_for('index'))
    user = User(username=username, email=email, password_hash=generate_password_hash(password))
    db.session.add(user)
    db.session.commit()
    login_user(user)
    flash('Welcome to TextbookSwap! You start with 500 credits.', 'success')
    return redirect(url_for('index'))

@app.route('/login', methods=['POST'])
def login():
    username = request.form.get('username')
    password = request.form.get('password')
    user = User.query.filter_by(username=username).first()
    if user and check_password_hash(user.password_hash, password):
        login_user(user)
        flash('Logged in as ' + username, 'success')
        return redirect(url_for('index'))
    flash('Invalid credentials – check your username and password.', 'danger')
    return redirect(url_for('index'))

@app.route('/logout')
@login_required
def logout():
    logout_user()
    flash('Logged out. See you next lecture!', 'info')
    return redirect(url_for('index'))

# ---------- Seed data ----------
def seed_sample_data():
    if User.query.first() is None:
        # Create demo users
        demo_seller = User(username='alice', email='alice@university.edu', password_hash=generate_password_hash('password123'), credits=500)
        demo_renter = User(username='bob', email='bob@university.edu', password_hash=generate_password_hash('password123'), credits=500)
        db.session.add_all([demo_seller, demo_renter])
        db.session.commit()

        # Create a sample textbook with a placeholder original condition photo
        textbook = Textbook(
            title='Introduction to Algorithms',
            author='Cormen, Leiserson, Rivest, Stein',
            isbn='978-0262033848',
            description='Classic algorithms textbook, 3rd edition.',
            condition_description='Excellent condition, no highlights.',
            rental_price=25.0,
            deposit_amount=50.0,
            seller_id=demo_seller.id,
            status='available'
        )
        db.session.add(textbook)
        db.session.commit()

        # Ensure sample directory and create a placeholder image
        sample_dir = os.path.join(app.root_path, 'static', 'uploads', 'sample')
        os.makedirs(sample_dir, exist_ok=True)
        placeholder_path = os.path.join(sample_dir, 'book_original.jpg')
        if not os.path.exists(placeholder_path):
            # Create a simple blue book-shaped placeholder with PIL
            img = Image.new('RGB', (200, 300), color=(73, 109, 137))
            # Could add text but not necessary
            img.save(placeholder_path, 'JPEG')

        # Add condition photo for the textbook
        photo = ConditionPhoto(textbook_id=textbook.id, filename='uploads/sample/book_original.jpg')
        db.session.add(photo)
        db.session.commit()
        print('Sample data seeded.')

@app.before_request
def create_tables():
    db.create_all()
    # seed if empty
    if not hasattr(app, '_seeded'):
        with app.app_context():
            seed_sample_data()
            app._seeded = True

if __name__ == '__main__':
    app.run(debug=True)
# hmm
# not sure why
# good enough
