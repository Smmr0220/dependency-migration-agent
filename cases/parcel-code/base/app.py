from pydantic import BaseModel, constr


class Parcel(BaseModel):
    code: constr(regex=r"^PK-[0-9]{4}$")
