from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.db_errors import classify_integrity_error
from app.deps import get_current_user
from app.models import Follow, User
from app.schemas import PublicUserOut, UserOut

router = APIRouter(prefix="/users", tags=["users"])

# Constraints on `follows` that follow_user knows how to handle - see
# app/db_errors.py for how each backend identifies them. Matched exactly, so a
# future constraint on `follows` re-raises instead of being misclassified.
_FOLLOW_PRIMARY_KEY = frozenset(
    {
        "follows_pkey",  # Postgres
        "follows.follower_id, follows.followed_id",  # SQLite
    }
)
_FOLLOW_USER_FOREIGN_KEYS = frozenset(
    {
        "follows_follower_id_fkey",  # Postgres
        "follows_followed_id_fkey",  # Postgres
        # SQLite doesn't say which foreign key failed. Both of `follows`' foreign
        # keys reference users, so on SQLite any FK violation here qualifies.
        None,
    }
)


def _get_user_or_404(username: str, db: Session) -> User:
    user = db.query(User).filter(User.username == username.lower()).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="user not found")
    return user


@router.get("/me", response_model=UserOut)
def read_current_user(current_user: User = Depends(get_current_user)) -> User:
    return current_user


@router.get("/{username}", response_model=PublicUserOut)
def read_user(username: str, db: Session = Depends(get_db)) -> User:
    return _get_user_or_404(username, db)


@router.post("/{username}/follow", status_code=status.HTTP_204_NO_CONTENT)
def follow_user(
    username: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    target = _get_user_or_404(username, db)
    if target.id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="cannot follow yourself"
        )

    db.add(Follow(follower_id=current_user.id, followed_id=target.id))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        violation = classify_integrity_error(exc)
        # A duplicate-follow race violates the composite primary key.
        if violation.kind == "unique" and violation.constraint in _FOLLOW_PRIMARY_KEY:
            return  # already following — idempotent success
        # A foreign-key violation means the target user was deleted between the
        # _get_user_or_404 check above and this insert — return 404 instead of 500.
        if violation.kind == "foreign_key" and violation.constraint in _FOLLOW_USER_FOREIGN_KEYS:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="user not found"
            ) from exc
        raise


@router.delete("/{username}/follow", status_code=status.HTTP_204_NO_CONTENT)
def unfollow_user(
    username: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    target = _get_user_or_404(username, db)
    db.query(Follow).filter(
        Follow.follower_id == current_user.id, Follow.followed_id == target.id
    ).delete()
    db.commit()


@router.get("/{username}/followers", response_model=list[PublicUserOut])
def list_followers(
    username: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[User]:
    target = _get_user_or_404(username, db)
    follows = (
        db.query(Follow)
        .options(joinedload(Follow.follower))
        .filter(Follow.followed_id == target.id)
        .order_by(Follow.created_at, Follow.follower_id)
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [f.follower for f in follows]


@router.get("/{username}/following", response_model=list[PublicUserOut])
def list_following(
    username: str,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[User]:
    target = _get_user_or_404(username, db)
    follows = (
        db.query(Follow)
        .options(joinedload(Follow.followed))
        .filter(Follow.follower_id == target.id)
        .order_by(Follow.created_at, Follow.followed_id)
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [f.followed for f in follows]
