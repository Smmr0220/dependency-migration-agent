from pydantic import BaseModel


class Profile(BaseModel):
    user_id: int
    name: str

    class Config:
        orm_mode = True


def read_profile(record):
    return Profile.from_orm(record)
