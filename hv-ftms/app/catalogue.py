"""Demo catalogue (synthetic products, prices in INR). Loaded once when the catalogue is empty."""
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Product

# (sku, name, category, price, emoji, description)
DEMO_PRODUCTS = [
    ("GRO-001", "Basmati Rice 5 kg", "Groceries", "649.00", "\U0001F35A", "Long-grain aged basmati"),
    ("GRO-002", "Toor Dal 1 kg", "Groceries", "169.00", "\U0001FAD8", "Unpolished split pigeon peas"),
    ("GRO-003", "Whole Wheat Atta 10 kg", "Groceries", "420.00", "\U0001F33E", "Stone-ground chakki atta"),
    ("GRO-004", "Sunflower Oil 1 L", "Groceries", "135.00", "\U0001F33B", "Refined sunflower oil"),
    ("GRO-005", "Sugar 1 kg", "Groceries", "48.00", "\U0001F36C", "Fine grain sugar"),
    ("DAI-001", "Full Cream Milk 1 L", "Dairy", "68.00", "\U0001F95B", "Pasteurised full cream milk"),
    ("DAI-002", "Paneer 200 g", "Dairy", "95.00", "\U0001F9C0", "Fresh cottage cheese"),
    ("DAI-003", "Curd 400 g", "Dairy", "42.00", "\U0001F963", "Set dahi"),
    ("SNK-001", "Masala Chips 150 g", "Snacks", "40.00", "\U0001F35F", "Spicy potato chips"),
    ("SNK-002", "Chocolate Cookies 300 g", "Snacks", "85.00", "\U0001F36A", "Choco-chip cookies"),
    ("SNK-003", "Roasted Almonds 250 g", "Snacks", "245.00", "\U0001F330", "Lightly salted"),
    ("BEV-001", "Green Tea 100 bags", "Beverages", "230.00", "\U0001F375", "Antioxidant-rich tea bags"),
    ("BEV-002", "Instant Coffee 100 g", "Beverages", "310.00", "☕", "Freeze-dried coffee"),
    ("BEV-003", "Orange Juice 1 L", "Beverages", "110.00", "\U0001F9C3", "No added sugar"),
    ("HOM-001", "Dishwash Liquid 750 ml", "Household", "125.00", "\U0001F9FC", "Lemon fragrance"),
    ("HOM-002", "Laundry Detergent 2 kg", "Household", "395.00", "\U0001F9FA", "Front and top load"),
    ("HOM-003", "LED Bulb 9 W (pack of 4)", "Household", "299.00", "\U0001F4A1", "Cool daylight"),
    ("ELE-001", "Wireless Mouse", "Electronics", "699.00", "\U0001F5B1️", "2.4 GHz optical mouse"),
    ("ELE-002", "Bluetooth Earbuds", "Electronics", "1799.00", "\U0001F3A7", "20 h battery with case"),
    ("ELE-003", "Power Bank 10000 mAh", "Electronics", "1199.00", "\U0001F50B", "Fast charging"),
    ("ELE-004", "USB-C Cable 1 m", "Electronics", "249.00", "\U0001F50C", "Braided, 60 W"),
    ("FAS-001", "Cotton T-Shirt", "Fashion", "499.00", "\U0001F455", "100% cotton, regular fit"),
    ("FAS-002", "Running Shoes", "Fashion", "2299.00", "\U0001F45F", "Lightweight mesh"),
    ("BKS-001", "Python Programming Book", "Books", "599.00", "\U0001F4D8", "Beginner to intermediate"),
    ("BKS-002", "Notebook A4 (pack of 5)", "Books", "275.00", "\U0001F4D3", "Ruled, 180 pages each"),
]


def seed_products(db: Session, stock: int = 500) -> int:
    if db.scalar(select(func.count()).select_from(Product)):
        return 0
    for sku, name, category, price, emoji, desc in DEMO_PRODUCTS:
        db.add(Product(sku=sku, name=name, category=category, price=Decimal(price), stock=stock, emoji=emoji, description=desc))
    db.commit()
    return len(DEMO_PRODUCTS)
