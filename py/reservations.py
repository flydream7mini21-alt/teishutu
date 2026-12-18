import re
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


TABLE_NAME = "Reservations"
RESOURCE_TYPES = {
    "room": "会議室",
    "vehicle": "社用車",
    "equipment": "備品",
    "interview": "面談枠",
}
RESOURCES = {
    "room-a": ("room", "会議室 A"),
    "room-b": ("room", "会議室 B"),
    "vehicle-1": ("vehicle", "社用車 1"),
    "projector-1": ("equipment", "プロジェクター 1"),
    "interview-1": ("interview", "面談枠 1"),
}
START_TIMES = tuple(f"{hour:02}:00" for hour in range(9, 17))
END_TIMES = tuple(f"{hour:02}:00" for hour in range(10, 18))
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReservationConflict(Exception):
    pass


class ReservationNotFound(Exception):
    pass


def find_reservation(client: Any, reservation_id: str) -> dict[str, Any]:
    for item in list_all_reservations(client):
        if item.get("reservation_id") == reservation_id:
            return item
    raise ReservationNotFound


def _same_reservation_key(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        left.get("resource_date") == right.get("resource_date")
        and left.get("slot") == right.get("slot")
    )


def _condition_error(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


def update_reservation(
    client: Any,
    reservation_id: str,
    payload: dict[str, str],
) -> dict[str, Any]:
    validated = validate_reservation_payload(payload)
    existing = find_reservation(client, reservation_id)
    updated = reservation_item(validated, reservation_id)
    updated["created_at"] = existing.get("created_at", updated["created_at"])

    if _same_reservation_key(existing, updated):
        try:
            client.put_item(
                Item=updated,
                ConditionExpression="attribute_exists(#slot) AND #reservation_id = :reservation_id",
                ExpressionAttributeNames={
                    "#slot": "slot",
                    "#reservation_id": "reservation_id",
                },
                ExpressionAttributeValues={":reservation_id": reservation_id},
            )
        except ClientError as error:
            code = _condition_error(error)
            if code == "ConditionalCheckFailedException":
                raise ReservationNotFound
            raise
        return updated

    dynamodb_client = getattr(getattr(client, "meta", None), "client", None)
    if dynamodb_client is not None:
        try:
            from boto3.dynamodb.types import TypeSerializer

            serializer = TypeSerializer()
            dynamodb_client.transact_write_items(
                TransactItems=[
                    {
                        "Delete": {
                            "TableName": TABLE_NAME,
                            "Key": {
                                "resource_date": serializer.serialize(existing["resource_date"]),
                                "slot": serializer.serialize(existing["slot"]),
                            },
                            "ConditionExpression": "attribute_exists(#slot) AND #reservation_id = :reservation_id",
                            "ExpressionAttributeNames": {
                                "#slot": "slot",
                                "#reservation_id": "reservation_id",
                            },
                            "ExpressionAttributeValues": {
                                ":reservation_id": serializer.serialize(reservation_id)
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": TABLE_NAME,
                            "Item": {key: serializer.serialize(value) for key, value in updated.items()},
                            "ConditionExpression": "attribute_not_exists(#slot)",
                            "ExpressionAttributeNames": {"#slot": "slot"},
                        }
                    },
                ]
            )
        except ClientError as error:
            code = _condition_error(error)
            if code == "TransactionCanceledException":
                reasons = error.response.get("CancellationReasons", [])
                for reason in reasons:
                    if reason.get("Code") == "ConditionalCheckFailed":
                        return _raise_move_conflict_or_missing(reasons, existing, client)
            raise
        return updated

    target = client.get_item(
        Key={"resource_date": updated["resource_date"], "slot": updated["slot"]}
    ).get("Item")
    if target is not None:
        raise ReservationConflict
    try:
        client.put_item(
            Item=updated,
            ConditionExpression="attribute_not_exists(#slot)",
            ExpressionAttributeNames={"#slot": "slot"},
        )
        client.delete_item(
            Key={"resource_date": existing["resource_date"], "slot": existing["slot"]}
        )
    except ClientError as error:
        if _condition_error(error) == "ConditionalCheckFailedException":
            raise ReservationConflict from error
        raise
    return updated


def _raise_move_conflict_or_missing(
    reasons: list[dict[str, Any]],
    existing: dict[str, Any],
    client: Any,
) -> dict[str, Any]:
    if len(reasons) > 1 and reasons[1].get("Code") == "ConditionalCheckFailed":
        raise ReservationConflict
    if len(reasons) > 0 and reasons[0].get("Code") == "ConditionalCheckFailed":
        raise ReservationNotFound
    raise ReservationConflict


def delete_reservation(client: Any, reservation_id: str) -> dict[str, Any]:
    existing = find_reservation(client, reservation_id)
    dynamodb_client = getattr(getattr(client, "meta", None), "client", None)
    if dynamodb_client is not None:
        try:
            from boto3.dynamodb.types import TypeSerializer

            serializer = TypeSerializer()
            dynamodb_client.transact_write_items(
                TransactItems=[
                    {
                        "Delete": {
                            "TableName": TABLE_NAME,
                            "Key": {
                                "resource_date": serializer.serialize(existing["resource_date"]),
                                "slot": serializer.serialize(existing["slot"]),
                            },
                            "ConditionExpression": "attribute_exists(#slot) AND #reservation_id = :reservation_id",
                            "ExpressionAttributeNames": {
                                "#slot": "slot",
                                "#reservation_id": "reservation_id",
                            },
                            "ExpressionAttributeValues": {
                                ":reservation_id": serializer.serialize(reservation_id)
                            },
                        }
                    }
                ]
            )
        except ClientError as error:
            if _condition_error(error) == "TransactionCanceledException":
                raise ReservationNotFound
            raise
    else:
        try:
            client.delete_item(
                Key={"resource_date": existing["resource_date"], "slot": existing["slot"]}
            )
        except ClientError as error:
            raise
    return existing

def validate_reservation_payload(payload: Any) -> dict[str, str]:
    required = {"resource_id", "date", "start_time", "end_time", "user_name"}
    if not isinstance(payload, dict) or set(payload) != required:
        raise ValueError("設備・日付・時間・予約者名を入力してください。")

    resource_id = payload["resource_id"]
    if not isinstance(resource_id, str) or resource_id not in RESOURCES:
        raise ValueError("予約する設備を選択してください。")

    raw_date = validate_schedule_date(payload["date"])

    start_time = payload["start_time"]
    end_time = payload["end_time"]
    if start_time not in START_TIMES or end_time not in END_TIMES:
        raise ValueError("予約時間は9時から17時までの1時間枠で選択してください。")
    if END_TIMES.index(end_time) != START_TIMES.index(start_time):
        raise ValueError("終了時間は開始時間の1時間後を選択してください。")
    if raw_date == date.today().isoformat() and start_time <= datetime.now().strftime("%H:%M"):
        raise ValueError("開始時刻を過ぎた予約枠は選択できません。")

    user_name = payload["user_name"]
    if (
        not isinstance(user_name, str)
        or not user_name.strip()
        or len(user_name.strip()) > 80
    ):
        raise ValueError("予約者名は1〜80文字で入力してください。")

    return {
        "resource_id": resource_id,
        "date": raw_date,
        "start_time": start_time,
        "end_time": end_time,
        "user_name": user_name.strip(),
    }


def validate_schedule_date(raw_date: Any) -> str:
    if not isinstance(raw_date, str) or not _DATE_PATTERN.fullmatch(raw_date):
        raise ValueError("日付を正しく入力してください。")
    try:
        selected_date = date.fromisoformat(raw_date)
    except ValueError as error:
        raise ValueError("日付を正しく入力してください。") from error
    today = date.today()
    if selected_date < today or selected_date > today + timedelta(days=30):
        raise ValueError("予約日は今日から30日以内で選択してください。")
    return raw_date


def available_start_times(selected_date: str) -> tuple[str, ...]:
    if selected_date != date.today().isoformat():
        return START_TIMES
    current_time = datetime.now().strftime("%H:%M")
    return tuple(start_time for start_time in START_TIMES if start_time > current_time)


def ensure_reservations_table(client: Any) -> None:
    try:
        client.describe_table(TableName=TABLE_NAME)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "ResourceNotFoundException":
            raise
        try:
            client.create_table(
                TableName=TABLE_NAME,
                KeySchema=[
                    {"AttributeName": "resource_date", "KeyType": "HASH"},
                    {"AttributeName": "slot", "KeyType": "RANGE"},
                ],
                AttributeDefinitions=[
                    {"AttributeName": "resource_date", "AttributeType": "S"},
                    {"AttributeName": "slot", "AttributeType": "S"},
                ],
                BillingMode="PAY_PER_REQUEST",
            )
        except ClientError as create_error:
            if create_error.response.get("Error", {}).get("Code") != "ResourceInUseException":
                raise
        client.get_waiter("table_exists").wait(
            TableName=TABLE_NAME,
            WaiterConfig={"Delay": 1, "MaxAttempts": 10},
        )


def reservation_item(payload: dict[str, str], reservation_id: str | None = None) -> dict[str, Any]:
    resource_type, resource_name = RESOURCES[payload["resource_id"]]
    return {
        "resource_date": f"{payload['resource_id']}#{payload['date']}",
        "slot": payload["start_time"],
        "reservation_id": reservation_id or str(uuid.uuid4()),
        "resource_id": payload["resource_id"],
        "resource_type": resource_type,
        "resource_name": resource_name,
        "date": payload["date"],
        "start_time": payload["start_time"],
        "end_time": payload["end_time"],
        "user_name": payload["user_name"],
        "created_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
    }


def put_reservation(client: Any, item: dict[str, Any]) -> None:
    try:
        client.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(#slot)",
            ExpressionAttributeNames={"#slot": "slot"},
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise ReservationConflict from error
        raise


def list_reservations(client: Any, resource_id: str, selected_date: str) -> list[dict[str, Any]]:
    response = client.query(
        KeyConditionExpression=Key("resource_date").eq(f"{resource_id}#{selected_date}"),
    )
    return response.get("Items", [])


def list_all_reservations(client: Any) -> list[dict[str, Any]]:
    """全予約を取得（作成日時順でソート）"""
    items = []
    scan_kwargs = {}
    while True:
        response = client.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
        scan_kwargs = {"ExclusiveStartKey": last_evaluated_key}
    # created_at で降順ソート（新しい順）
    return sorted(items, key=lambda item: item.get("created_at", ""), reverse=True)
