import json
from decimal import Decimal

import boto3


ENDPOINT_URL = "http://localhost:8000"
TABLE_NAME = "VscodeDemo"


def json_default(value: object) -> int | float:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def main() -> None:
    dynamodb = boto3.resource(
        "dynamodb",
        endpoint_url=ENDPOINT_URL,
        region_name="us-east-1",
        aws_access_key_id="local",
        aws_secret_access_key="local",
    )

    existing_tables = dynamodb.meta.client.list_tables()["TableNames"]
    if TABLE_NAME not in existing_tables:
        table = dynamodb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        table.wait_until_exists()
        print("Created table:", TABLE_NAME)
    else:
        table = dynamodb.Table(TABLE_NAME)
        print("Using existing table:", TABLE_NAME)

    table.put_item(
        Item={
            "id": "hello-world",
            "message": "DynamoDB Local に接続できました",
            "count": 1,
        }
    )
    print("Created or replaced the sample item.")

    item = table.get_item(Key={"id": "hello-world"})["Item"]
    print("Read item:", json.dumps(item, ensure_ascii=False, default=json_default))

    result = table.update_item(
        Key={"id": "hello-world"},
        UpdateExpression="SET #count = #count + :increment",
        ExpressionAttributeNames={"#count": "count"},
        ExpressionAttributeValues={":increment": 1},
        ReturnValues="ALL_NEW",
    )
    print(
        "Updated item:",
        json.dumps(result["Attributes"], ensure_ascii=False, default=json_default),
    )

    table.put_item(Item={"id": "delete-demo", "message": "Temporary item"})
    table.delete_item(Key={"id": "delete-demo"})
    print("Created and deleted a temporary item.")
    print(f"\nDone. The {TABLE_NAME} table and hello-world item remain in the local data folder.")


if __name__ == "__main__":
    main()
