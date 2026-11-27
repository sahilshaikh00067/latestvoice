from django.db import migrations


def remove_legacy_caller_id(apps, schema_editor):
    connection = schema_editor.connection
    table_name = "api_voicemediafile"

    with connection.cursor() as cursor:
        columns = [
            column.name
            for column in connection.introspection.get_table_description(
                cursor,
                table_name,
            )
        ]

        if "caller_id" in columns:
            quote = connection.ops.quote_name
            cursor.execute(
                f"ALTER TABLE {quote(table_name)} DROP COLUMN {quote('caller_id')}"
            )


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0018_voicecampaign_no_answer"),
    ]

    operations = [
        migrations.RunPython(
            remove_legacy_caller_id,
            migrations.RunPython.noop,
        ),
    ]