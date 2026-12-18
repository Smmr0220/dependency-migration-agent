from pydantic import BaseModel, root_validator


class Stock(BaseModel):
    total: int
    reserved: int

    @root_validator
    def check_reservation(cls, values):
        if values["reserved"] > values["total"]:
            raise ValueError("reservation exceeds stock")
        return values
