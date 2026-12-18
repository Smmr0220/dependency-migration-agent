from decimal import Decimal

from pydantic import BaseModel


class Invoice(BaseModel):
    amount: Decimal


def invoice_json(amount):
    return Invoice(amount=amount).json()
